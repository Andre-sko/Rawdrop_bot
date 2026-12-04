"""Bot commands end to end with mocked APIs: /routes, /passes, /postauto, /notices, auto-delete."""

import time

import httpx
import pytest

import bot
import notices
import passes_ap
import traffic_alerts
from helpers import ROAD_CLOSED, FakeBot, context, datex_feed as feed, datex_record as rec, message_update, mock_client, run

FEED = feed(
    rec("p1", "RoadOrCarriagewayOrLaneManagement", "Col du Grand-Saint-Bernard : route fermée (fermeture hivernale)", ROAD_CLOSED),
    rec("n1", "WinterDrivingManagement", "Route du Simplon, Brig - Gondo : chaînes à neige obligatoires"),
    rec("w1", "MaintenanceWorks", "A9 Riddes : travaux de nuit"),
    rec("f1", "RoadOrCarriagewayOrLaneManagement", "Furkapass : route fermée, avalanche", ROAD_CLOSED),
)
NOW = int(time.time())
GTFS = {"entity": [
    {"id": "x1", "alert": {"activePeriod": [{"start": str(NOW - 3600), "end": str(NOW + 7200)}],
     "informedEntity": [{"agencyId": "801", "routeId": "91-451"}],
     "headerText": {"translation": [{"text": "Sierre - Vissoie - Grimentz : déviation", "language": "fr"}]},
     "descriptionText": {"translation": [{"text": "Sierre - Vissoie - Grimentz : déviation. Route fermée à St-Jean, "
                                                  "arrêt St-Jean non desservi.", "language": "fr"}]}}},
    {"id": "x2", "alert": {"activePeriod": [{"start": str(NOW - 999999), "end": str(NOW - 3600)}],
     "headerText": {"translation": [{"text": "Old Grimentz disruption", "language": "fr"}]}}},
    {"id": "x3", "alert": {"headerText": {"translation": [{"text": "Zürich HB: Gleis 7 gesperrt", "language": "de"}]}}},
]}


def handler(req):
    if "Soap_Datex2" in str(req.url):
        return httpx.Response(200, content=FEED)
    if "gtfs-sa" in str(req.url):
        return httpx.Response(200, json=GTFS)
    return httpx.Response(404)


@pytest.fixture
def setup():
    b = FakeBot()
    bot.LEVEL[1] = "admin"
    data = {"watcher": traffic_alerts.Watcher(), "notices": notices.State()}
    return b, data


def call(b, data, cmd, args):
    upd = message_update(b, 1, "/x")
    run(cmd(upd, context(b, mock_client(handler), args=args, bot_data=data)))
    return b.texts(1)[-1]


def test_routes(setup):
    out = call(*setup, bot.cmd_routes, ["VS"])
    assert out.startswith("<b>🛣️ VS — Valais</b>")
    assert out.index("Grand-Saint-Bernard") < out.index("Simplon") < out.index("Riddes")  # closures first
    assert "Source: FEDRO" in out


def test_routes_snow_filter(setup):
    out = call(*setup, bot.cmd_routes, ["VS", "snow"])
    assert "❄️ snow/ice/chains only" in out and "Simplon" in out and "Riddes" not in out


def test_routes_alerts_on(setup):
    b, data = setup
    out = call(b, data, bot.cmd_routes, ["on", "snow"])
    assert "Real-time alerts on — VS" in out and "❄️ snow/ice/chains" in out
    assert data["watcher"].subs["1"]["cats"] == ["closed", "accident", "winter"]


def test_passes(setup):
    out = call(*setup, bot.cmd_passes, [])
    lines = [l for l in out.splitlines() if l.startswith(("⛔", "❄️", "✅"))]
    assert lines[0].startswith("⛔ <b>Grand-Saint-Bernard") or lines[0].startswith("⛔ <b>Furka")
    assert any(l.startswith("❄️ <b>Simplon") for l in lines)
    assert any(l.startswith("✅ <b>Forclaz</b> — no closure in the feed") for l in lines)
    assert "alpen-paesse" not in out  # off without permission


def test_postauto(setup):
    out = call(*setup, bot.cmd_postauto, ["Grimentz"])
    assert "1 disruption(s)" in out and "St-Jean non desservi" in out and "🕒 until" in out
    assert "Old Grimentz" not in out and "Zürich" not in out


def test_notices_empty_before_first_round(setup):
    out = call(*setup, bot.cmd_notices, [])
    assert "first check hasn't finished" in out


def test_alpen_paesse_parser():
    html = """<table><tr><td><a href='/en/alpenpaesse/simplonpass'>Simplonpass</a></td>
    <td>Open, snow covered. Risk of slippery ice</td><td>Unchanged valid since:: 11.11.2026, 06:12</td></tr>
    <tr><td><a>Grosser Sankt Bernhard</a></td><td>Closed for the winter</td>
    <td>Unchanged valid since:: 19.10.2026, 07:39</td></tr></table>"""
    assert passes_ap.parse(html) == {
        "Simplonpass": {"status": "Open, snow covered. Risk of slippery ice", "open": True, "since": "11.11.2026 06:12"},
        "Grosser Sankt Bernhard": {"status": "Closed for the winter", "open": False, "since": "19.10.2026 07:39"},
    }


def test_auto_delete_schedule(monkeypatch):
    deleted = []

    async def fake_delete(self, chat_id, message_id):
        deleted.append(message_id)
        return True

    monkeypatch.setattr(bot.ExtBot, "delete_message", fake_delete)
    bot.schedule_delete(1, 100)
    bot.schedule_delete(1, 101)
    assert [x[1] for x in bot._to_delete] == [100, 101]
    hours = (bot._to_delete[0][2] - time.time()) / 3600
    assert 9.9 < hours <= 10
    assert bot.DELETE_QUEUE_FILE.exists()
    n = run(bot.delete_now(object(), [bot._to_delete[0]]))
    assert n == 1 and deleted == [100]
