"""Commune notices: discovery, baseline, new notices, robots.txt."""

import asyncio

import httpx
import pytest

import notices
from helpers import mock_client, run

HOME = """<html><body><nav><a href="/fr/commune">Commune</a><a href="https://facebook.com/x">FB</a></nav>
<a href="/fr/actualites-infos-10.html">Actualités et infos</a>
<a href="/fr/travaux-fermeture-routes-chemins-190.html">Travaux, fermeture de routes et de chemins</a>
<a href="/fr/tourisme">Tourisme</a></body></html>"""


def works_page(with_new_notice: bool) -> str:
    new = ("""<div class="news"><h3>Route des Rotsecs</h3><p>Fermeture du 16 novembre au 15 décembre 2026 pour
    la réfection d'un enrochement. Une déviation sera mise en place.</p>
    <a href="/data/plan_fermeture_rotsecs.pdf">Plan</a></div>""" if with_new_notice else "")
    return f"""<html><body>{new}<div class="news"><h3>Saint-Jean – demi-pont</h3>
    <p>Les travaux du demi-pont à la sortie de St-Jean direction Grimentz nécessitent une fermeture complète
    le mercredi 11 novembre de 8h00 à 17h00. Déviation par la route des Morasses.</p>
    <a href="/data/plan_fermeture_st-jean.pdf">Plan de fermeture</a></div>
    <p>Bureau communal: lundi-vendredi 8h-12h</p></body></html>"""


@pytest.fixture
def site():
    state = {"new": False}

    def handler(req):
        u = str(req.url)
        if "wikidata" in u:
            return httpx.Response(200, json={"results": {"bindings": [
                {"cLabel": {"value": "Anniviers"}, "site": {"value": "https://www.anniviers.org/"}},
                {"cLabel": {"value": "Conthey"}, "site": {"value": "https://www.conthey.ch/"}},
                {"cLabel": {"value": "Inden"}}]}})
        if u.endswith("/robots.txt"):
            if "conthey" in u:
                return httpx.Response(200, text="User-agent: *\nDisallow: /")
            return httpx.Response(404)
        if "anniviers.org" in u:
            if "travaux" in u:
                return httpx.Response(200, text=works_page(state["new"]), headers={"content-type": "text/html"})
            if "actualites" in u:
                return httpx.Response(200, text="<a href='/fr/tourisme'>Ski</a>", headers={"content-type": "text/html"})
            return httpx.Response(200, text=HOME, headers={"content-type": "text/html"})
        return httpx.Response(404)

    return state, mock_client(handler)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    real = asyncio.sleep

    async def fast(s, *a):
        await real(0)

    monkeypatch.setattr(notices.asyncio, "sleep", fast)


def test_baseline_then_new_notice(site):
    flags, client = site
    s = notices.State()
    assert run(notices.full_round(client, s)) == []                       # first pass: baseline only
    pages = s.communes["Anniviers"]["pages"]
    assert pages[0].endswith("travaux-fermeture-routes-chemins-190.html")  # strongest page first
    assert "robots.txt" in s.communes["Conthey"]["error"]
    assert "Canton du Valais — mobilité" in s.communes                       # built-in cantonal source

    flags["new"] = True
    new = run(notices.full_round(client, s))
    assert len(new) == 1
    assert new[0]["commune"] == "Anniviers"
    assert new[0]["url"].endswith("plan_fermeture_rotsecs.pdf")
    assert "Route des Rotsecs" in new[0]["text"] and not new[0]["text"].endswith("Plan")

    assert run(notices.full_round(client, s)) == []                       # nothing repeated


def test_state_persists_and_summary(site):
    flags, client = site
    s = notices.State()
    run(notices.full_round(client, s))
    flags["new"] = True
    run(notices.full_round(client, s))
    s2 = notices.State()
    summary = notices.status_summary(s2)
    assert summary["total"] == 4 and summary["notices"] == 1
    assert summary["no_site"] == ["Inden"]
    assert notices.recent(s2, commune="anniviers")[0]["commune"] == "Anniviers"


def test_text_only_notice_is_detected():
    html = """<html><body><p>Route de la Cour fermée à toute circulation du 3 au 5 décembre, déviation par le village.</p>
    <p>Horaires du bureau communal : 8h-12h.</p></body></html>"""
    found = notices.extract_notices(html, "https://example.ch/avis")
    assert len(found) == 1 and found[0]["url"].startswith("https://example.ch/avis#t")
