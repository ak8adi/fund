"""Tests für Auktions-Sortierung (Wert ÷ Gebot), Preis-Aktualisierung pro Scan und Auktions-Favoriten."""

import json
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from fundus import db, runner, scoring, views
from fundus.adapters import Adapter
from fundus.adapters.extract import price_from_page
from fundus.models import Listing


def _setup_market_search() -> int:
    sid = db.save_search({"query": "macbook pro 16"})
    for i, p in enumerate((950, 1000, 1050)):
        l = Listing(platform="tutti", external_id=f"m{i}", title=f"MacBook Pro 16 {i}", url=f"https://www.tutti.ch/de/vi/{900 + i}", price=p)
        db.upsert_listing(l, "neutral", [])
        db.add_hit(sid, l.key, False)
        db.update_hit_ai(sid, l.key, True, "passt", "gut", "ja")
    return sid


def test_auctions_sorted_by_deal_quality():
    sid = _setup_market_search()
    now = datetime.now(timezone.utc)
    # 1) endet am frühesten, aber Gebot schon über Wert (schlechter Deal)
    a_soon_dear = Listing(
        platform="ricardo", external_id="101", title="MacBook Pro 16 teuer bald",
        url="https://www.ricardo.ch/de/a/101/", price=1200, auction=True, bid_price=1200, bids=10,
        ends_at=now + timedelta(hours=1),
    )
    # 2) endet spät, aber bestes Gebot (bid_ratio am höchsten)
    a_best = Listing(
        platform="ricardo", external_id="102", title="MacBook Pro 16 schnaeppchen",
        url="https://www.ricardo.ch/de/a/102/", price=300, auction=True, bid_price=300, bids=2,
        ends_at=now + timedelta(days=3),
    )
    # 3) mittleres Gebot
    a_mid = Listing(
        platform="ricardo", external_id="103", title="MacBook Pro 16 mittel",
        url="https://www.ricardo.ch/de/a/103/", price=600, auction=True, bid_price=600, bids=4,
        ends_at=now + timedelta(days=1),
    )
    for l in (a_soon_dear, a_best, a_mid):
        db.upsert_listing(l, "neutral", [])
        db.add_hit(sid, l.key, False)
        db.update_hit_ai(sid, l.key, True, "passt", "gut", "ja")

    scoring.rescore_search(sid)
    v = views.build(sid)
    assert v["auctions"] == [a_best.key, a_mid.key, a_soon_dear.key]
    by_key = {o["key"]: o for o in v["offers"]}
    assert by_key[a_best.key]["bid_ratio"] > by_key[a_mid.key]["bid_ratio"] > by_key[a_soon_dear.key]["bid_ratio"]


def test_update_auction_syncs_pure_price_and_preserves_buy_now():
    pure = Listing(platform="ebay", external_id="e1", title="MacBook Pro 16", url="https://ebay/e1",
                   price=200, auction=True, bid_price=200, bids=1)
    db.upsert_listing(pure, "neutral", [])
    db.update_auction(pure.key, bid_price=350, bids=4, ends_at="2026-12-10T10:00:00+00:00")
    got = db.get_listing(pure.key)
    assert got["bid_price"] == 350 and got["price"] == 350 and got["bids"] == 4
    with db.connect() as c:
        hist = c.execute("SELECT price FROM price_history WHERE listing_key = ? ORDER BY rowid", (pure.key,)).fetchall()
    assert [r["price"] for r in hist] == [200.0, 350.0]

    buynow = Listing(platform="ricardo", external_id="r1", title="MacBook Pro 16", url="https://r/r1",
                     price=900, auction=True, bid_price=300, bids=2)
    db.upsert_listing(buynow, "neutral", [])
    db.update_auction(buynow.key, bid_price=420, bids=5)
    got2 = db.get_listing(buynow.key)
    assert got2["bid_price"] == 420 and got2["price"] == 900  # Sofortkauf bleibt erhalten


def test_check_listing_and_runner_refresh_ebay_auction_bids(monkeypatch):
    sid = _setup_market_search()
    old_auction = Listing(
        platform="ebay", external_id="v1|555|0", title="MacBook Pro 16 eBay Auktion",
        url="https://ebay/555", price=250, currency="CHF", auction=True, bid_price=250, bids=3,
        ends_at=datetime.now(timezone.utc) + timedelta(days=2), source="ebay:EBAY_DE",
        description_full="Bereits geladene Beschreibung",
    )
    db.upsert_listing(old_auction, "neutral", [])
    db.add_hit(sid, old_auction.key, False)
    db.update_hit_ai(sid, old_auction.key, True, "passt", "gut", "ja")

    class FakeEbayAdapter(Adapter):
        name = "ebay"
        label = "eBay"

        def sources(self):
            return ["ebay:EBAY_DE"]

        def search(self, query, source, min_price, max_price):
            return []  # alte Auktion fällt aus den neusten Suchtreffern heraus

        def item_details(self, item_id, marketplace="EBAY_DE"):
            return {
                "bid_price": 520.0, "bids": 11, "price": 520.0,
                "ends_at": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
                "description": "Aktualisierte Beschreibung", "location": "8000", "gone": False,
            }

    monkeypatch.setattr(runner, "all_adapters", lambda cfg: [FakeEbayAdapter(cfg)])
    monkeypatch.setattr(runner, "notify_hits", lambda *a, **k: [])
    runner.run("test", search_ids=[sid])

    refreshed = db.get_listing(old_auction.key)
    assert refreshed["bid_price"] == 520.0 and refreshed["price"] == 520.0 and refreshed["bids"] == 11
    v = views.build(sid)
    auc = next(o for o in v["offers"] if o["key"] == old_auction.key)
    assert auc["bid_chf"] == 520


def test_price_from_page_extracts_platform_prices():
    wh = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps({"props": {"pageProps": {"advertDetails": {"attributes": {"attribute": [{"name": "PRICE", "values": ["450"]}]}}}}})}</script>'
    assert price_from_page(wh, "willhaben") == 450.0

    ka = '<meta itemprop="price" content="399.00">'
    assert price_from_page(ka, "kleinanzeigen") == 399.0

    bl = '<script type="application/ld+json">{"@context":"https://schema.org","@type":"Product","offers":{"@type":"Offer","price":"6600","priceCurrency":"SEK"}}</script>'
    assert price_from_page(bl, "blocket") == 6600.0


def test_favorite_auction_persists_in_views_and_slim():
    sid = _setup_market_search()
    auc = Listing(
        platform="ricardo", external_id="777", title="MacBook Pro 16 Auktion Fav",
        url="https://www.ricardo.ch/de/a/777/", price=350, auction=True, bid_price=350, bids=1,
        ends_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    db.upsert_listing(auc, "neutral", [])
    db.add_hit(sid, auc.key, False)
    db.update_hit_ai(sid, auc.key, True, "passt", "gut", "ja")
    scoring.rescore_search(sid)

    with TestClient(__import__("fundus.web.app", fromlist=["app"]).app) as client:
        res = client.post(f"/search/{sid}/favorite", json={"key": auc.key}).json()
        assert res == {"ok": True, "favorite": True}

    v = views.build(sid)
    slim = views.slim_for_search(v)
    o = next(x for x in v["offers"] if x["key"] == auc.key)
    s_o = next(x for x in slim["offers"] if x["key"] == auc.key)
    assert o["favorite"] is True and s_o["favorite"] is True
