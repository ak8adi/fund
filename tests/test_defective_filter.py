"""Tests: defekte & ungeprüfte Inserate dürfen nie als Top-Angebot bewertet oder gemeldet werden."""

from datetime import datetime, timedelta, timezone
import json

from fundus import ai, auctions, db, notify, scoring, views
from fundus.adapters.scraped import RicardoAdapter
from fundus.config import get_config
from fundus.models import Listing


def test_is_defective_detection_and_negations():
    assert scoring.is_defective({"title": "MacBook Air M3 Bildschirm defekt"})
    assert scoring.is_defective({"title": "MacBook Pro 16 Ersatzteilspender"})
    assert scoring.is_defective({"title": "MacBook Pro", "description_full": "Hat iCloud-Sperre"})
    assert scoring.is_defective({"title": "MacBook Air", "ai_condition": "defekt"})
    assert scoring.is_defective({"title": "MacBook Air", "platform_condition": "defekt"})

    # Verneinungen dürfen nicht falsch positiv aussortiert werden
    assert not scoring.is_defective({"title": "MacBook Air", "description_full": "Top Zustand, keine Defekte"})
    assert not scoring.is_defective({"title": "MacBook Air", "description_full": "ohne Mängel, nicht kaputt"})
    # Wenn der Nutzer explizit nach Defekt/Bastler sucht, durchlassen
    assert not scoring.is_defective({"title": "MacBook Air Bildschirm defekt"}, {"query": "MacBook defekt"})


def test_ricardo_condition_key_extracted():
    data = {"props": {"pageProps": {"initialState": {"articles": [
        {"id": 1001, "title": "MacBook A", "buyNowPrice": 200, "conditionKey": "defective"},
        {"id": 1002, "title": "MacBook B", "buyNowPrice": 600, "conditionKey": "acceptable"},
        {"id": 1003, "title": "MacBook C", "buyNowPrice": 900, "conditionKey": "like_new"},
    ]}}}}
    page = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'
    by_id = {l.external_id: l for l in RicardoAdapter(get_config()).parse(page)}
    assert by_id["1001"].condition == "defekt"
    assert by_id["1002"].condition == "gebraucht"
    assert by_id["1003"].condition == "neuwertig"


def test_defective_never_scored_as_top_or_notified(monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "_publish", lambda cfg, payload: sent.append(payload) or True)
    get_config()["ntfy"]["topic"] = "t"
    sid = db.save_search({"query": "MacBook Air 15"})
    for i, p in enumerate((950, 1000, 1050)):
        l = Listing(platform="tutti", external_id=f"ok{i}", title=f"MacBook Air 15 M3 #{i}", url=f"https://x/{i}",
                    price=p, description_full="Einwandfreies Gerät")
        db.upsert_listing(l, "neutral", [])
        db.add_hit(sid, l.key, False)
        db.update_hit_ai(sid, l.key, True, "passt", "gut", "ja")

    bad = Listing(platform="tutti", external_id="bad1", title="MacBook Air 15 Schnäppchen", url="https://x/bad",
                  price=200, description_full="Display ist defekt, startet nur am externen Monitor",
                  condition="defekt", auction=True, bid_price=150,
                  ends_at=datetime.now(timezone.utc) + timedelta(minutes=30))
    db.upsert_listing(bad, "neutral", [])
    db.add_hit(sid, bad.key, True)
    ai._store_facts(db.get_search(sid), {
        "key": bad.key, "relevant": True, "reason": "Sehr günstig", "condition": "defekt", "shipping": "ja",
    })

    market = scoring.rescore_search(sid)
    assert market == 1000.0  # defektes 200-CHF-Inserat verfälscht Marktpreis nicht
    row = next(h for h in db.hits_for_search(sid, include_hidden=True) if h["key"] == bad.key)
    assert row["ai_relevant"] == 0 and row["ai_score"] is None
    assert views.ko_reason(row) == "defekt / beschädigt"
    assert notify.notify_top_hits(sid) == []
    assert not sent
    monkeypatch.setattr(auctions, "_refresh", lambda *a, **k: set())
    assert auctions.check() == 0


def test_unverified_ricardo_macbook_air_blocked_from_top_and_alarm(monkeypatch):
    get_config()["ntfy"]["topic"] = "t"
    monkeypatch.setattr(notify, "_publish", lambda *a, **k: True)
    sid = db.save_search({"query": "MacBook Air 15 16GB", "requirements": "mind. 16GB RAM, funktioniert einwandfrei"})
    for i, p in enumerate((980, 1025, 1070)):
        l = Listing(platform="tutti", external_id=f"r{i}", title=f"MacBook Air 15 16GB #{i}", url=f"https://x/r{i}",
                    price=p, description_full="Top Zustand, 16GB RAM")
        db.upsert_listing(l, "neutral", [])
        db.add_hit(sid, l.key, False)
        db.update_hit_ai(sid, l.key, True, "passt", "gut", "ja", req="ja")

    ric = Listing(
        platform="ricardo",
        external_id="1336770310",
        title="Apple MacBook Air M3 15 Zoll 2024",
        url="https://www.ricardo.ch/de/a/1336770310/",
        price=600,
        condition="gebraucht",
        shipping="ja",
        auction=True,
        bids=1,
        bid_price=395,
        ends_at=datetime.now(timezone.utc) + timedelta(minutes=45),
    )
    db.upsert_listing(ric, "neutral", [])
    db.add_hit(sid, ric.key, True)
    db.update_hit_ai(sid, ric.key, True, "Gesuchtes MacBook Air", "gebraucht", "ja", year=2024,
                     req="unklar", req_note="keine Beschreibung vorhanden")

    scoring.rescore_search(sid)
    hit = next(h for h in db.hits_for_search(sid) if h["key"] == ric.key)
    assert hit["ai_score"] <= 59 and hit["ai_tier"] in ("B", "C")

    d = views.build(sid)
    offer = next(o for o in d["offers"] if o["key"] == ric.key)
    assert offer["unverified"] is True and offer["front"] is False

    assert notify.notify_top_hits(sid) == []
    monkeypatch.setattr(auctions, "_refresh", lambda *a, **k: set())
    assert auctions.check() == 0
