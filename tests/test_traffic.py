"""Traffic feed: parsing, categories, canton filter, passes and real-time alerts."""

import httpx

import traffic
import traffic_alerts
from helpers import ROAD_CLOSED, datex_feed as feed, datex_record as rec, mock_client, run


def categories(*records):
    return {s["id"]: s["category"] for s in traffic.parse(feed(*records))}


def test_categories():
    cats = categories(
        rec("w1", "MaintenanceWorks", "A9 Riddes : travaux de nuit"),
        rec("c1", "RoadOrCarriagewayOrLaneManagement", "Col du Grand-Saint-Bernard : route fermée", ROAD_CLOSED),
        rec("a1", "Accident", "A9 Conthey : accident, voie droite bloquée"),  # one lane, not a closure
        rec("a2", "Accident", "Route du Simplon : accident, route fermée", ROAD_CLOSED),
        rec("j1", "AbnormalTraffic", "A9 Sion-Est : bouchon de 3 km",
            "<abnormalTrafficType>stationaryTraffic</abnormalTrafficType>"),
        rec("n1", "WinterDrivingManagement", "Route du Simplon : chaînes à neige obligatoires"),
        rec("l1", "MaintenanceWorks", "A9 Riddes : travaux, voie de gauche fermée"),
    )
    assert cats == {"w1": "works", "c1": "closed", "a1": "accident", "a2": "closed",
                    "j1": "traffic", "n1": "winter", "l1": "works"}


def test_cancelled_records_are_skipped():
    xml = feed(rec("x", "AbnormalTraffic", "Sion: message levé", "<cancel>true</cancel>"),
               rec("y", "MaintenanceWorks", "A9 Sion : travaux"))
    assert [s["id"] for s in traffic.parse(xml)] == ["y"]


def test_preferred_language_is_french():
    xml = feed('<situation id="s"><situationRecord xsi:type="MaintenanceWorks"><generalPublicComment><comment>'
               '<values><value lang="de">A9 Riddes: Bauarbeiten</value><value lang="fr">A9 Riddes : travaux</value>'
               '</values></comment></generalPublicComment></situationRecord></situation>')
    assert traffic.parse(xml)[0]["text"] == "A9 Riddes : travaux"


def test_filter_by_canton_and_category():
    data = traffic.parse(feed(
        rec("vs", "MaintenanceWorks", "A9 Martigny → Brigue, entre Riddes et Sion-Ouest : travaux"),
        rec("pass", "RoadOrCarriagewayOrLaneManagement", "Col du Grand-Saint-Bernard : route fermée", ROAD_CLOSED),
        rec("vd", "Accident", "A1 Lausanne → Genève, Morges : accident"),
    ))
    assert [s["id"] for s in traffic.filter_situations(data, "VS")[1]] == ["pass", "vs"]  # closures first
    assert [s["id"] for s in traffic.filter_situations(data, "VS", "closed")[1]] == ["pass"]
    assert [s["id"] for s in traffic.filter_situations(data, "VD")[1]] == ["vd"]
    assert [s["id"] for s in traffic.filter_situations(data, "Riddes")[1]] == ["vs"]
    assert traffic.filter_situations(data, "ZH")[1] == []


def test_snow_closure_icon():
    s = traffic.parse(feed(rec("n", "RoadOrCarriagewayOrLaneManagement",
                                "Route du Simplon : route fermée en raison de chutes de neige", ROAD_CLOSED)))[0]
    assert traffic.format_situation(s).startswith("⛔❄️")


def test_fetch_sends_soap_request_with_token():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, content=feed(rec("a", "MaintenanceWorks", "A9 Sion : travaux")))

    data = run(traffic.fetch(mock_client(handler)))
    assert len(data) == 1
    r = seen[0]
    assert r.headers["Authorization"] == "Bearer test-token"
    assert r.headers["SOAPAction"].endswith("pullTrafficMessages")
    assert b"FEDRO" in r.content


def test_pass_status():
    data = traffic.parse(feed(
        rec("p", "RoadOrCarriagewayOrLaneManagement", "Col du Grand-Saint-Bernard : route fermée", ROAD_CLOSED),
        rec("n", "WinterDrivingManagement", "Route du Simplon, Brig - Gondo : chaînes à neige obligatoires"),
    ))
    status = {p["name"]: p["status"] for p in traffic.pass_status(data, traffic.PASSES_VS)}
    assert status["Grand-Saint-Bernard"] == "closed"
    assert status["Simplon"] == "winter"
    assert status["Furka"] == "clear"


# ---------------------------------------------------------------- real-time alerts

GSB = rec("p1", "RoadOrCarriagewayOrLaneManagement", "Col du Grand-Saint-Bernard : route fermée (fermeture hivernale)", ROAD_CLOSED)
WORKS = rec("w1", "MaintenanceWorks", "A9 Riddes : travaux de nuit")
CHAINS = rec("n1", "WinterDrivingManagement", "Route du Simplon, Brig - Gondo : chaînes à neige obligatoires")
SNOW_CLOSED = rec("n1", "RoadOrCarriagewayOrLaneManagement", "Route du Simplon, Brig - Gondo : route fermée en raison de chutes de neige", ROAD_CLOSED)
ACCIDENT_VD = rec("a2", "Accident", "A1 Morges : accident, voie de gauche bloquée")
JULIER = rec("j1", "RoadOrCarriagewayOrLaneManagement", "Julierpass : route fermée (neige)", ROAD_CLOSED)


def deliveries(w, xml):
    events = w.compare(traffic.parse(xml))
    return {cid: [(e["kind"], e.get("pass") or e["category"]) for e in events if w.wants(e, sub)]
            for cid, sub in w.subs.items()}


def test_alert_rounds():
    w = traffic_alerts.Watcher()
    w.subscribe(1, "VS", "")       # closures + accidents in Valais
    w.subscribe(2, "VS", "snow")   # + winter
    w.set_passes(3, True)          # passes anywhere in Switzerland

    assert deliveries(w, feed(GSB, WORKS)) == {"1": [], "2": [], "3": []}            # baseline, no alerts
    assert deliveries(w, feed(GSB, WORKS, CHAINS, ACCIDENT_VD)) == {
        "1": [], "2": [("new", "Simplon")], "3": [("new", "Simplon")]}               # VD accident: not Valais
    assert deliveries(w, feed(GSB, WORKS, SNOW_CLOSED, ACCIDENT_VD, JULIER)) == {
        "1": [("worse", "Simplon")], "2": [("worse", "Simplon")],
        "3": [("worse", "Simplon"), ("new", "Julier")]}
    assert deliveries(w, feed()) == {"1": [], "2": [], "3": []}                      # empty feed = failure
    assert deliveries(w, feed(GSB, WORKS, ACCIDENT_VD, JULIER)) == {
        "1": [("reopened", "Simplon")], "2": [("reopened", "Simplon")], "3": [("reopened", "Simplon")]}


def test_alert_state_persists():
    w = traffic_alerts.Watcher()
    w.subscribe(1, "VS")
    w.compare(traffic.parse(feed(GSB)))
    w2 = traffic_alerts.Watcher()
    assert list(w2.subs) == ["1"] and list(w2.active) == ["p1"] and w2.started


def test_format_event():
    ev = {"kind": "reopened", "category": "closed", "text": "Simplon : route fermée", "pass": "Simplon"}
    assert traffic_alerts.format_event(ev).startswith("✅ <b>Ended / reopened</b> [Simplon]")
