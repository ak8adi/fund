"""Tests: Blocket-Inaktiv/Såld-Erkennung, schwedische Defekte & externe Auktionen + Badges."""

import json
from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient

from fundus import db, scoring, trust, views
from fundus.adapters.extract import status_from_page
from fundus.models import Listing
from fundus.web import app as webapp


def test_status_from_page_blocket_badges():
    assert status_from_page('<h1>Mac</h1><div class="badge--negative font-bold mb-16">Inaktiv</div>') == "gone"
    assert status_from_page('<h1>Mac</h1><div class="badge--warning font-bold mb-16">Såld</div>') == "gone"
    assert status_from_page('<h1>Mac</h1><div class="badge--warning">Reserverad</div>') == "reserved"
    assert status_from_page('"availability": "https://schema.org/SoldOut"') == "gone"
    assert status_from_page('"availability": "https://schema.org/InStock"') is None


def test_swedish_water_damage_marked_defective():
    assert scoring.is_defective({"title": "MacBook Air 15", "description_full": "OBS. Blev fuktskadad våren 2024"})
    assert scoring.is_defective({"title": "MacBook", "description_full": "Skärmen är trasig"})


def test_blocket_external_auction_not_top_deal_and_renders_cleanly():
    sid = db.save_search({"query": "MacBook Air 15 16GB"})
    for i, p in enumerate((900, 1000, 1100)):
        l = Listing(platform="tutti", external_id=f"ok{i}", title=f"MacBook Air 15 16GB #{i}",
                    url=f"https://x/{i}", price=p, description_full="16GB RAM")
        db.upsert_listing(l, "neutral", [])
        db.add_hit(sid, l.key, False)
        db.update_hit_ai(sid, l.key, True, "passt", "gut", "ja")

    ext_auc = Listing(
        platform="blocket", external_id="28406158",
        title='MacBook Air 15" (M2, 2023) – 16 GB RAM',
        url="https://www.blocket.se/recommerce/forsale/item/28406158",
        price=100, currency="SEK",
        description_full="Finns i Rävlanda och säljs på nätauktion på vaxxa.se.",
    )
    db.upsert_listing(ext_auc, "neutral", [])
    db.add_hit(sid, ext_auc.key, True)
    db.update_hit_ai(sid, ext_auc.key, True, "passt", "gut", "ja")

    ric_auc = Listing(
        platform="ricardo", external_id="999",
        title="MacBook Air 15 16GB Auktion", url="https://r/999",
        price=300, auction=True, bid_price=300,
        ends_at=datetime.now(timezone.utc) + timedelta(hours=2),
    )
    db.upsert_listing(ric_auc, "neutral", [])
    db.add_hit(sid, ric_auc.key, False)
    db.update_hit_ai(sid, ric_auc.key, True, "passt", "neuwertig", "ja")

    market = scoring.rescore_search(sid)
    assert market == 1000.0  # 100 SEK (~8 CHF) darf Marktpreis nicht nach unten ziehen

    h = next(x for x in db.hits_for_search(sid) if x["key"] == ext_auc.key)
    assert trust.is_external_auction(h) and trust.is_auction(h) and trust.bidding(h)
    assert h["ai_score"] is None

    d = views.build(sid)
    offer = next(o for o in d["offers"] if o["key"] == ext_auc.key)
    assert offer["front"] is False and offer["auction"] is True and offer["bidding"] is True
    assert ext_auc.key in d["auctions"]

    with TestClient(webapp.app) as client:
        ov = client.get(f"/api/overview/offers/{sid}?limit=4")
        assert ov.status_code == 200
        assert "🔨 Auktion" in ov.text
        res = client.get(f"/search/{sid}/results")
        assert res.status_code == 200 and "extern (Preis offen)" in res.text
