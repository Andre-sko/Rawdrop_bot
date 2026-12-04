"""Fakes for Telegram and builders for test data."""

import asyncio
from types import SimpleNamespace as SN

import httpx


class FakeBot:
    """Records everything the bot would send to Telegram."""

    username = "DeliveryTestBot"

    def __init__(self, members: dict[int, str] | None = None):
        self.log: list[tuple] = []      # (target, text, reply_markup)
        self.members = members or {}    # user id -> status in the group
        self._n = 0

    async def send_message(self, chat_id, text, **k):
        self._n += 1
        self.log.append((chat_id, text, k.get("reply_markup")))
        return SN(chat_id=chat_id, message_id=self._n)

    async def send_chat_action(self, *a, **k):
        pass

    async def get_chat_member(self, group_id, uid):
        if uid not in self.members:
            raise Exception("user not found")
        return SN(status=self.members[uid])

    async def approve_chat_join_request(self, group_id, uid):
        self.log.append(("APPROVED", uid, None))
        self.members[uid] = "member"

    async def decline_chat_join_request(self, group_id, uid):
        self.log.append(("DECLINED", uid, None))

    async def create_chat_invite_link(self, group_id, **k):
        self.log.append(("LINK", k, None))
        return SN(invite_link="https://t.me/+single-use")

    async def edit_message_text(self, text, chat_id, message_id, **k):
        self.log.append(("EDIT", chat_id, text.splitlines()[-1]))

    def texts(self, target=None) -> list[str]:
        return [str(t) for (who, t, _) in self.log if target is None or who == target]

    def buttons(self) -> list[str]:
        out = []
        for _, _, mk in self.log:
            if hasattr(mk, "inline_keyboard"):
                out += [b.text for row in mk.inline_keyboard for b in row]
        return out


def user(uid, name="User"):
    return SN(id=uid, first_name=name, last_name=None, username=name.lower())


def message_update(bot: FakeBot, uid, text, name="User", chat_type="private", chat_id=None):
    chat_id = chat_id or uid

    async def reply_text(t, **k):
        bot.log.append((chat_id, t, k.get("reply_markup")))

    async def delete():
        bot.log.append(("DELETED", text, None))

    m = SN(text=text, reply_text=reply_text, delete=delete, message_id=1, chat_id=chat_id)
    return SN(chat_join_request=None, chat_member=None, callback_query=None, message=m, effective_message=m,
              effective_user=user(uid, name), effective_chat=SN(id=chat_id, type=chat_type))


def button_update(uid, data, name="User"):
    answers = []

    async def answer(text=None, show_alert=False):
        answers.append(text)

    async def edit_markup(*a, **k):
        pass

    q = SN(data=data, answer=answer, edit_message_reply_markup=edit_markup, from_user=user(uid, name), answers=answers)
    return SN(chat_join_request=None, chat_member=None, callback_query=q, message=None, effective_message=None,
              effective_user=user(uid, name), effective_chat=SN(id=uid, type="private"))


def context(bot: FakeBot, client: httpx.AsyncClient | None = None, args=None, bot_data=None, store=None):
    """A minimal CallbackContext. `store` keeps user_data between calls for the same user."""
    user_data = store if store is not None else {}
    data = {"http": client} if client else {}
    data.update(bot_data or {})
    return SN(bot=bot, user_data=user_data, args=args or [], application=SN(bot_data=data))


def mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- DATEX II builders

def datex_record(sid, rec_type, text, extra="", lang="fr"):
    return (f'<situation id="{sid}"><situationRecord id="{sid}.1" xsi:type="{rec_type}">{extra}'
            f'<generalPublicComment><comment><values><value lang="{lang}">{text}</value></values></comment>'
            f'</generalPublicComment></situationRecord></situation>')


def datex_feed(*records) -> bytes:
    return ('<d2LogicalModel xmlns="http://datex2.eu/schema/2/2_0" '
            'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">' + "".join(records) + "</d2LogicalModel>").encode()


ROAD_CLOSED = "<roadOrCarriagewayOrLaneManagementType>roadClosed</roadOrCarriagewayOrLaneManagementType>"
