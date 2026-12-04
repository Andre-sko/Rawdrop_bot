"""Address lookups: name variants, label parsing, the combined search and list mode."""

import io
import shutil

import httpx
import pytest

import bot
import label
import sources
from helpers import FakeBot, context, message_update, mock_client, run

ATOM = '''<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"
 xmlns:openSearch="http://a9.com/-/spec/opensearchrss/1.0/" xmlns:tel="http://tel.search.ch/api/spec/result/1.0/">
<openSearch:totalResults>{n}</openSearch:totalResults>{entries}</feed>'''
ENTRY = '''<entry><title>Mueller, Hans</title><tel:type>Person</tel:type><tel:name>Mueller</tel:name>
<tel:firstname>Hans</tel:firstname><tel:street>Route de Savoie</tel:street><tel:streetno>12</tel:streetno>
<tel:zip>1964</tel:zip><tel:city>Conthey</tel:city><tel:canton>VS</tel:canton><tel:phone>+41271234567</tel:phone></entry>'''


def fake_apis(req: httpx.Request) -> httpx.Response:
    u = str(req.url)
    if "search.ch" in u:
        if req.url.params["was"] == "Hans Mueller":  # only the "ue" spelling is listed
            return httpx.Response(200, content=ATOM.format(n=1, entries=ENTRY).encode())
        return httpx.Response(200, content=ATOM.format(n=0, entries="").encode())
    if "SearchServer" in u:
        labels = ["Route de Savoie 10", "Route de Savoie 2", "Route de Savoie 12a", "Route de Savoie 1"]
        return httpx.Response(200, json={"results": [{"attrs": {"label": f"{l} <b>1964 Conthey</b>"}} for l in labels]})
    if "identify" in u:
        return httpx.Response(200, json={"results": [{"attributes": {
            "dplz4": 1964, "dplzname": "Conthey", "strname": ["Route de Savoie"], "deinr": "12"}}]})
    if "nominatim" in u:
        return httpx.Response(200, json=[])
    return httpx.Response(404)


def test_name_variants():
    assert sources.name_variants("Hans Müller")[:3] == ["Hans Müller", "Hans Mueller", "Hans Muller"]
    assert "Müller" in sources.name_variants("Mueller")


@pytest.mark.parametrize("text,expected", [
    ("1964", False), ("Route de Savoie, Conthey", True), ("Bahnhofstrasse 3 Brig", True),
    ("Ch. des Vignes 1964", True), ("Conthey", False),
])
def test_has_street(text, expected):
    assert sources.has_street(text) is expected


def test_label_parse_with_recipient_heading():
    text = ("Absender: Shop AG\nIndustriestrasse 5\n8000 Zürich\n\nEmpfänger:\nHans Müller\nRoute de Savoie\n"
            "1964 Conthey\nTel. 079 123 45 67\nSendung 99.60.123456.78901234")
    assert label.parse(text) == {"name": "Hans Müller", "street": "Route de Savoie", "postcode": "1964",
                                 "locality": "Conthey", "phone": "079 123 45 67"}


def test_label_parse_takes_last_block_without_heading():
    info = label.parse("Shop AG\nBahnhofstr. 1\n3900 Brig\nMaria Rossi\nRue du Rhône 14\n1950 Sion")
    assert (info["name"], info["street"], info["postcode"]) == ("Maria Rossi", "Rue du Rhône 14", "1950")


@pytest.mark.skipif(not shutil.which("tesseract"), reason="tesseract not installed")
def test_ocr_on_rendered_label():
    from PIL import Image, ImageDraw, ImageFont
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 34)
    except OSError:
        pytest.skip("DejaVu font not available")
    img = Image.new("RGB", (1000, 700), "white")
    d = ImageDraw.Draw(img)
    for i, line in enumerate(["Empfänger:", "Hans Müller", "Route de Savoie", "1964 Conthey", "Tel. 079 123 45 67"]):
        d.text((40, 30 + i * 70), line, fill="black", font=font)
    buf = io.BytesIO()
    img.save(buf, "JPEG")
    info = label.parse(label.read_image(buf.getvalue()))
    assert info and info["postcode"] == "1964" and "Conthey" in info["locality"]


def test_search_finds_variant_and_builds_buttons():
    b = FakeBot()
    ctx = context(b, mock_client(fake_apis))
    text, kb = run(bot.search("Hans Müller", "1964", "1964", ctx))
    assert "Found as “Hans Mueller”" in text
    assert "Route de Savoie 12" in text and "+41271234567" in text
    assert [btn.text for btn in kb.inline_keyboard[0]] == ["🗺️ Map 1", "🔢 Street numbers 1"]


def test_search_not_found_shows_street_numbers_sorted():
    ctx = context(FakeBot(), mock_client(fake_apis))
    text, kb = run(bot.search("Nobody", "Route de Savoie, 1964", "Route de Savoie, 1964", ctx))
    assert "Not in the phone directory." in text
    numbers = text.split("Existing numbers (4):</b>\n")[1].splitlines()
    assert [n.split(" 1964")[0] for n in numbers] == [
        "Route de Savoie 1", "Route de Savoie 2", "Route de Savoie 10", "Route de Savoie 12a"]
    assert kb is None


def test_gps_area():
    a = run(sources.area_from_gps(46.22, 7.30, mock_client(fake_apis)))
    assert a == {"postcode": "1964", "locality": "Conthey", "street": "Route de Savoie", "number": "12"}


def test_list_mode():
    b = FakeBot()
    bot.LEVEL[1] = "member"
    upd = message_update(b, 1, "x")
    run(bot.list_mode(upd, context(b, mock_client(fake_apis)), ["Hans Müller ; 1964", "Nobody ; 1964"]))
    out = b.texts(1)[-1]
    assert out.startswith("📋 1/2 found") and "❌ not found" in out
