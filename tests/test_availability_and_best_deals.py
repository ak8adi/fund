"""Regressionstests für Redirect-auf-Kategorie, Willhaben-Status/Beschreibung, Platzhalterpreise und Pareto-Filter."""

import json
import pytest

from fundus import db, scoring, views
from fundus.adapters import base
from fundus.adapters.base import GoneError, _check_redirect_gone, fetch_html
from fundus.adapters.extract import extract_description_from_page, status_from_page
from fundus.models import Listing


def test_redirect_to_category_raises_gone(monkeypatch):
    class Resp:
        def __init__(self, url, text="<html>ok</html>"):
            self.status_code = 200
            self.url = url
            self.text = text

    monkeypatch.setattr(base, "CURL_AVAILABLE", True)

    # Willhaben: gelöschtes Inserat leitet mit 200 auf Marktplatz-Kategorie + ?fromExpiredAdId=… um
    wh_req = "https://www.willhaben.at/iad/kaufen-und-verkaufen/d/apple-macbook-air-1424604094/"
    wh_fin = "https://www.willhaben.at/iad/kaufen-und-verkaufen/marktplatz/computer-tablets/notebooks-5831?fromExpiredAdId=1424604094"
    monkeypatch.setattr(base.curl_requests, "get", lambda *a, **k: Resp(wh_fin))
    with pytest.raises(GoneError):
        fetch_html(wh_req)

    # Kleinanzeigen mobil: leitet ohne srchrslt-adexpired auf /s-notebooks/... um
    ka_req = "https://www.kleinanzeigen.de/s-anzeige/macbook/3565777972-278-7349"
    ka_fin = "https://www.kleinanzeigen.de/s-notebooks/woerth-an-der-donau/c278l9751"
    monkeypatch.setattr(base.curl_requests, "get", lambda *a, **k: Resp(ka_fin))
    with pytest.raises(GoneError):
        fetch_html(ka_req)

    # Tutti & Blocket Umleitungen auf Start-/Suchseite
    with pytest.raises(GoneError):
        _check_redirect_gone("https://www.tutti.ch/de/vi/12345", "https://www.tutti.ch/de")
    with pytest.raises(GoneError):
        _check_redirect_gone("https://www.blocket.se/recommerce/forsale/item/12345", "https://www.blocket.se/recommerce/forsale/search")

    # Gültiger Slug-Redirect (bleibt auf Detailpfad /vi/) und normale Suchseite sind KEIN GoneError
    _check_redirect_gone("https://www.tutti.ch/de/vi/84423475", "https://www.tutti.ch/de/vi/zuerich/haushalt/moebel/poaeng/84423475")
    _check_redirect_gone("https://www.willhaben.at/iad/kaufen-und-verkaufen/marktplatz?keyword=macbook", "https://www.willhaben.at/iad/kaufen-und-verkaufen/marktplatz?keyword=macbook")


def test_willhaben_status_from_page():
    assert status_from_page('{"advertStatus":{"id":"reserved","description":"reserviert","statusId":50}}') == "reserved"
    assert status_from_page('<span data-testid="contact-box-price-box-price-label">RESERVIERT</span>') == "reserved"
    assert status_from_page('{"advertStatus":{"id":"active","description":"aktiv","statusId":50}}') is None
    assert status_from_page('{"advertStatus":{"id":"expired","description":"abgelaufen"}}') == "gone"
    assert status_from_page('{"advertStatus":{"id":"deleted","description":"gelöscht"}}') == "gone"


def test_willhaben_extract_description_ignores_paylivery_tooltip():
    next_data = {
        "props": {
            "pageProps": {
                "advertDetails": {
                    "advertStatus": {"id": "active", "description": "aktiv"},
                    "attributes": {
                        "attribute": [
                            {"name": "PRICE", "values": ["300"]},
                            {"name": "DESCRIPTION", "values": ["<p>Kaum genutztes MacBook</p><p>Top Zustand, 16GB RAM</p>"]},
                        ]
                    },
                }
            }
        }
    }
    html = (
        '<div class="paylivery-description">Wähle als nächstes Paketgröße und Versandanbieter.</div>'
        f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(next_data)}</script>'
    )
    desc = extract_description_from_page(html, "willhaben")
    assert desc is not None
    assert "Kaum genutztes MacBook" in desc
    assert "Paketgröße" not in desc


def test_pareto_prefers_verified_req_ja_over_unklar():
    offers = [
        {"pay": 600, "value": 1400, "ko": None, "front": False, "req": "unklar"},
        {"pay": 850, "value": 1700, "ko": None, "front": False, "req": "ja"},
        {"pay": 1200, "value": 1600, "ko": None, "front": False, "req": "ja"},
    ]
    views.pareto(offers)
    assert offers[0]["front"] is False
    assert offers[1]["front"] is True

    # Wenn kein Angebot req=='ja' hat, bleibt bestehendes Verhalten erhalten
    only_unklar = [
        {"pay": 600, "value": 1400, "ko": None, "front": False, "req": "unklar"},
        {"pay": 900, "value": 1300, "ko": None, "front": False, "req": "unklar"},
    ]
    views.pareto(only_unklar)
    assert only_unklar[0]["front"] is True

    no_req = [
        {"pay": 600, "value": 1400, "ko": None, "front": False, "req": None},
    ]
    views.pareto(no_req)
    assert no_req[0]["front"] is True


def test_placeholder_price_excluded_as_ko_and_zero_score():
    assert scoring.is_placeholder_price({"price": 1.0}, reference=40.0) is True
    assert scoring.is_placeholder_price({"price": 15.0, "ai_reason": "Relevanter Pi, Preis ist Platzhalter."}, reference=40.0) is True
    assert scoring.is_placeholder_price({"price": 5.0, "ai_reason": "Relevanter Raspberry Pi Pico Neu."}, reference=40.0) is False

    assert views.ko_reason({"price": 1.0}, pay=7, reference=40.0) == "Platzhalterpreis"
    assert views.ko_reason({"price": 20.0, "ai_reason": "Preis ist Platzhalter"}, pay=20, reference=40.0) == "Platzhalterpreis"

    score, reason, _ = scoring.score_hit({"price": 1.0, "currency": "CHF", "ai_condition": "gut"}, market=40.0, fx={"CHF": 1.0})
    assert score == 0
    assert "Platzhalterpreis" in reason


def test_regular_front_sorts_before_cheap_risk_front():
    sid = db.save_search({"query": "macbook pro"})
    fx = {"CHF": 1.0}
    # Marktpreis ~ 1000 CHF durch 3 reguläre Inserate setzen
    for i, p in enumerate((950, 1000, 1050)):
        l = Listing(platform="tutti", external_id=f"m{i}", title=f"MacBook Pro {p}", url=f"https://www.tutti.ch/de/vi/900{i}", price=p)
        db.upsert_listing(l, "ok", [])
        db.add_hit(sid, l.key, False)
        db.update_hit_ai(sid, l.key, True, "MacBook Pro", "sehr gut")
    # Verdächtig günstiges Angebot (< 35% von 1000 = 250 CHF)
    cheap = Listing(platform="tutti", external_id="9999", title="MacBook Pro 250", url="https://www.tutti.ch/de/vi/9999", price=250)
    db.upsert_listing(cheap, "ok", [])
    db.add_hit(sid, cheap.key, False)
    db.update_hit_ai(sid, cheap.key, True, "MacBook Pro", "sehr gut")

    scoring.rescore_search(sid)
    built = views.build(sid)
    fronts = [o for o in built["offers"] if o["front"]]
    assert len(fronts) >= 2
    # Reguläre Top-Angebote kommen VOR cheap_risk
    assert fronts[0]["cheap_risk"] is False
    assert any(o["cheap_risk"] for o in fronts)
    assert fronts[-1]["cheap_risk"] is True


def test_price_head_matches_best_deals_and_links_directly():
    from urllib.parse import quote
    from fastapi.testclient import TestClient
    from fundus.web import app as webapp

    sid = db.save_search({"query": "macbook pro", "requirements": "mindestens 2021"})
    unclear = Listing(platform="tutti", external_id="u1", title="MacBook Pro unklar", url="https://www.tutti.ch/de/vi/7001", price=600)
    db.upsert_listing(unclear, "ok", [])
    db.add_hit(sid, unclear.key, False)
    db.update_hit_ai(sid, unclear.key, True, "MacBook Pro", "gut", req="unklar", req_note="Baujahr fehlt")

    verified = []
    for i, p in enumerate((750, 900, 1000)):
        l = Listing(platform="tutti", external_id=f"v{i}", title=f"MacBook Pro 2021 {p}", url=f"https://www.tutti.ch/de/vi/{7100 + i}", price=p)
        db.upsert_listing(l, "ok", [])
        db.add_hit(sid, l.key, False)
        db.update_hit_ai(sid, l.key, True, "MacBook Pro 2021", "sehr gut", year=2021, req="ja")
        verified.append(l)

    scoring.rescore_search(sid)
    built = views.build(sid)
    assert built["head"]["used"]["key"] == verified[0].key
    assert built["head"]["used"]["pay"] >= 750

    with TestClient(webapp.app) as client:
        html = client.get(f"/search/{sid}").text
        expected_href = f'/go/{quote(verified[0].key, safe="")}'
        assert f'<a class="tile used" href="{expected_href}"' in html
        assert 'href="#beste-gebote"' not in html
