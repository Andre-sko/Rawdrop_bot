"""Access control: levels, the questionnaire, admin decisions, and group behaviour."""

import pytest
from telegram.ext import ApplicationHandlerStop

import access
import bot
from helpers import FakeBot, button_update, context, message_update, run, user

ANSWERS = ["José Silva", "DPD Sion", "Sion and Conthey", "Rui"]


@pytest.fixture
def b():
    return FakeBot(members={20: "member", 30: "administrator"})  # 20 = colleague, 30 = group admin


STORES: dict = {}


def ctx(b, uid):
    return context(b, store=STORES.setdefault(uid, {}))


@pytest.fixture(autouse=True)
def fresh_stores():
    STORES.clear()


def passes(b, upd, uid) -> bool:
    """Runs the gatekeeper; True if the update goes through to the commands."""
    try:
        run(bot.gatekeeper(upd, ctx(b, uid)))
        return True
    except ApplicationHandlerStop:
        return False


def fill_questionnaire(b, uid, name):
    passes(b, button_update(uid, "acq:start", name), uid)
    for a in ANSWERS:
        passes(b, message_update(b, uid, a, name), uid)
    passes(b, button_update(uid, "acq:rules:yes", name), uid)


def test_levels(b):
    assert passes(b, message_update(b, 20, "Hans ; 1964"), 20) and bot.LEVEL[20] == "member"
    assert passes(b, message_update(b, 30, "/street x"), 30) and bot.LEVEL[30] == "group_admin"
    assert passes(b, message_update(b, 10, "hi"), 10) and bot.LEVEL[10] == "admin"


def test_stranger_direct_request_accepted(b):
    assert not passes(b, message_update(b, 50, "hello", "Ze"), 50)
    assert "📝 Request access" in b.buttons()
    fill_questionnaire(b, 50, "Ze")
    assert access.request_of(50)["status"] == "pending"
    card = b.texts(10)[-1]
    assert "Access request" in card and "José Silva" in card and "wrote to the bot" in card

    passes(b, message_update(b, 50, "so?", "Ze"), 50)
    assert "being reviewed" in b.texts(50)[-1]

    run(access.admin_button(button_update(10, "acd:ok:50", "Andre"), ctx(b, 10)))
    assert access.request_of(50)["status"] == "accepted"
    assert "https://t.me/+single-use" in b.texts(50)[-1]
    link = next(x for x in b.log if x[0] == "LINK")[1]
    assert link["member_limit"] == 1


def test_invite_request_refused_with_note(b):
    jr = type("U", (), {})()
    jr.chat_join_request = type("JR", (), {"chat": type("C", (), {"id": -100})(), "from_user": user(60, "Max"),
                                           "user_chat_id": 60})()
    jr.chat_member = None
    assert not passes(b, jr, 60)
    assert "We got your request to join the group" in b.texts(60)[0]
    for a in ANSWERS:
        passes(b, message_update(b, 60, a, "Max"), 60)
    passes(b, button_update(60, "acq:rules:yes", "Max"), 60)
    assert "group invite link" in b.texts(10)[-1]

    passes(b, button_update(10, "acd:note:60", "Andre"), 10)
    run(access.admin_button(button_update(10, "acd:note:60", "Andre"), ctx(b, 10)))
    assert not passes(b, message_update(b, 10, "Valais drivers only.", "Andre"), 10)  # note consumed
    assert ("DECLINED", 60, None) in b.log
    assert b.texts(60)[-1].endswith("Note from the admin:\nValais drivers only.")

    passes(b, message_update(b, 60, "why?", "Max"), 60)
    assert "You can ask again from" in b.texts(60)[-1]


def test_non_admin_cannot_decide(b):
    fill_questionnaire(b, 50, "Ze")
    upd = button_update(20, "acd:ok:50", "Rui")
    run(access.admin_button(upd, ctx(b, 20)))
    assert upd.callback_query.answers == ["Admins only."]
    assert access.request_of(50)["status"] == "pending"


def test_rules_not_accepted(b):
    passes(b, button_update(50, "acq:start", "Ze"), 50)
    for a in ANSWERS:
        passes(b, message_update(b, 50, a, "Ze"), 50)
    passes(b, button_update(50, "acq:rules:no", "Ze"), 50)
    assert access.request_of(50)["status"] == "withdrawn"
    assert b.texts(10) == []


@pytest.mark.parametrize("text,goes_through", [
    ("/routes VS", True), ("/routes@DeliveryTestBot on", True), ("/passes", True),
    ("/street Route de Savoie 1964", False), ("good morning all", False),
])
def test_group_commands(b, text, goes_through):
    assert passes(b, message_update(b, 20, text, "Rui", "supergroup", -100), 20) is goes_through


def test_private_lookup_in_group_is_deleted(b):
    passes(b, message_update(b, 20, "/street Route de Savoie 1964", "Rui", "supergroup", -100), 20)
    assert ("DELETED", "/street Route de Savoie 1964", None) in b.log
    assert "private-only" in b.texts(-100)[-1]
    assert "🔒 Open the bot in private" in b.buttons()


def test_other_groups_ignored_and_groupid(b):
    assert not passes(b, message_update(b, 20, "/routes VS", "Rui", "group", -999), 20)
    passes(b, message_update(b, 30, "/groupid", "Ana", "supergroup", -100), 30)
    assert b.texts(-100) == []                               # group admin is not a bot admin
    passes(b, message_update(b, 10, "/groupid", "Andre", "supergroup", -100), 10)
    assert "This group's ID: -100" in b.texts(-100)[-1]


def test_admin_only_actions_in_group(b):
    member = message_update(b, 20, "/routes on", "Rui", "supergroup", -100)
    passes(b, member, 20)
    assert run(bot.admins_only_in_group(member)) is True
    admin = message_update(b, 30, "/routes on", "Ana", "supergroup", -100)
    passes(b, admin, 30)
    assert run(bot.admins_only_in_group(admin)) is False


def test_leaving_group_loses_access(b):
    assert passes(b, message_update(b, 20, "x"), 20)
    del b.members[20]
    access.forget(20)
    assert not passes(b, message_update(b, 20, "Hans ; 1964"), 20)
    assert "📝 Request access" in b.buttons()
