"""Versandangabe der Plattform («Nur Abholung») schlägt die KI-Schätzung – auf allen Plattformen gleich."""

from fundus import ai, db, delivery
from fundus.adapters.extract import shipping_from_page
from fundus.adapters.willhaben import WillhabenAdapter
from fundus.models import Listing

# Ausschnitte echter Inseratseiten (Oktober 2026)
KA_PAGE = '"labstest":"","Versand":"nein","posterid":"43683547","Verkaeufer":"privat"'
TUTTI_PAGE = ('<dl class="a"><dt class="b"><span class="c">Versand verfügbar</span></dt><dd class="d">'
              '<span class="MuiTypography-root e">Nein</span></dd></dl>')
WH_PAGE = ('<div data-testid="attribute-title" ><span >Übergabe</span></div>'
           '<div data-testid="attribute-value" >Selbstabholung</div>')


def test_shipping_from_detail_pages():
    assert shipping_from_page(KA_PAGE, "kleinanzeigen") == "nein"
    assert shipping_from_page(KA_PAGE.replace("nein", "ja"), "kleinanzeigen") == "ja"
    assert shipping_from_page(TUTTI_PAGE, "tutti") == "nein"
    assert shipping_from_page(TUTTI_PAGE.replace("Nein", "Ja"), "anibis") == "ja"
    assert shipping_from_page(WH_PAGE, "willhaben") == "nein"
    assert shipping_from_page(WH_PAGE.replace("Selbstabholung", "Selbstabholung, Versand"), "willhaben") == "ja"
    assert shipping_from_page("<p>Nur Abholung</p>", "tutti") is None  # Text ist Sache der KI


def test_shipping_from_search_cards():
    def wh(tree, p2p="false"):
        return {"attributes": {"attribute": [{"name": "categorytreeattributeids", "values": [tree]},
                                             {"name": "p2penabled", "values": [p2p]}]}}
    assert WillhabenAdapter.shipping(wh("[2535;2536, 21;23]")) == "nein"
    assert WillhabenAdapter.shipping(wh("[2535;2537, 2535;2536]")) == "ja"
    assert WillhabenAdapter.shipping(wh("[21;23]", "true")) == "ja"
    assert WillhabenAdapter.shipping(wh("[21;23]")) is None


def _hit(sid, require_shipping=True):
    l = Listing(platform="kleinanzeigen", external_id="3555803943", title="Windeleimer Magic Majestic",
                url="https://x/1", price=10, currency="EUR", location="27257 Sudwalde")
    db.upsert_listing(l, "ok", [])
    db.add_hit(sid, l.key, False)
    return l


def test_platform_pickup_only_overrides_ai():
    # Fall Windeleimer: Suche «Nur mit Versand», Text sagt nichts, Kleinanzeigen zeigt «Nur Abholung»
    sid = db.save_search({"query": "magic majestic windeleimer", "require_shipping": True})
    l = _hit(sid)
    db.update_hit_ai(sid, l.key, True, "Gesuchter Eimer", "gut", "unbekannt")
    assert ai.apply_platform_shipping(l.key, "nein") == {sid}
    h = db.hits_for_search(sid, include_hidden=True)[0]
    assert h["ai_relevant"] == 0 and h["ai_reason"] == db.NO_SHIPPING and h["ai_shipping"] == "nein"
    assert ai.apply_platform_shipping(l.key, "nein") == set()  # unverändert: nichts zu tun

    # Plattform sagt später doch «Versand möglich»: neu prüfen statt aussortiert lassen
    ai.apply_platform_shipping(l.key, "ja")
    assert db.hits_for_search(sid, include_hidden=True)[0]["ai_relevant"] is None


def test_platform_flag_used_by_ai_and_delivery():
    sid = db.save_search({"query": "magic majestic windeleimer", "require_shipping": True})
    l = _hit(sid)
    ai.apply_platform_shipping(l.key, "nein")  # noch unbewertet: nur gemerkt
    search = db.get_search(sid)
    ai._store_facts(search, {"key": l.key, "relevant": True, "reason": "Gesuchter Eimer", "shipping": "ja"})
    h = db.hits_for_search(sid, include_hidden=True)[0]
    assert h["ai_relevant"] == 0 and h["ai_shipping"] == "nein"

    # Ohne «Nur mit Versand»: bleibt drin, aber als Abholung gerechnet
    sid2 = db.save_search({"query": "windeleimer", "require_shipping": False})
    db.add_hit(sid2, l.key, False)
    ai._store_facts(db.get_search(sid2), {"key": l.key, "relevant": True, "reason": "Eimer", "shipping": "ja"})
    h2 = db.hits_for_search(sid2)[0]
    assert h2["ai_relevant"] == 1 and h2["ai_shipping"] == "nein"
    assert delivery.plan(h2, {"EUR": 0.94}, {}).label.startswith("Abholung")


KA_MOBILE_PICKUP = """
<script>var x = {"versand":"false","adid":"3571202022"};</script>
<div id="vip-ad-pictures">
  <img src="https://img.kleinanzeigen.de/api/v1/prod-ads/images/e1/e1ebb769-7705-416c-9de6-fb6c1ccc7671?rule=$_35.AUTO" />
</div>
<header id="vip-ad-header">
  <div class="ad-keydetails--price-and-shipping">
    <div class="ad-keydetails--ad-price" id="vip-ad-price">115 €</div>
    <div class="ad-keydetails--shipping-header">
      Nur Abholung
    </div>
  </div>
</header>
<section id="vip-ad-description"><p id="viewad-description-text">Guter Zustand.</p></section>
<div class="similar-ads">
  <img src="https://img.kleinanzeigen.de/api/v1/prod-ads/images/ad/adfb55c9-e0cf-4871-b1e2-04873845b25d?rule=$_35.AUTO" />
</div>
"""


def test_kleinanzeigen_mobile_extractors():
    from fundus.adapters.extract import listing_images, price_from_page

    assert shipping_from_page(KA_MOBILE_PICKUP, "kleinanzeigen") == "nein"
    ka_ship_cost = KA_MOBILE_PICKUP.replace("Nur Abholung", "+ Versand ab 9,90 €")
    assert shipping_from_page(ka_ship_cost, "kleinanzeigen") == "ja"
    ka_ship_possible = KA_MOBILE_PICKUP.replace("Nur Abholung", "Versand möglich")
    assert shipping_from_page(ka_ship_possible, "kleinanzeigen") == "ja"
    # Desktop-Badge Fallback ohne Tracking-JSON
    ka_desktop_badge = '<span class="boxedarticle--details--shipping"> Nur Abholung</span>'
    assert shipping_from_page(ka_desktop_badge, "kleinanzeigen") == "nein"
    # Bidder-JSON allein ("versand":"false") darf nicht trügen
    assert shipping_from_page('{"versand":"false"}', "kleinanzeigen") is None

    assert price_from_page(KA_MOBILE_PICKUP, "kleinanzeigen") == 115.0
    imgs = listing_images(KA_MOBILE_PICKUP, "kleinanzeigen", "3571202022")
    assert imgs == ["https://img.kleinanzeigen.de/api/v1/prod-ads/images/e1/e1ebb769-7705-416c-9de6-fb6c1ccc7671?rule=$_59.AUTO"]


def test_platform_pickup_resets_ai_with_shipping_requirements():
    sid = db.save_search({
        "query": "Charlie Crane Levo",
        "require_shipping": False,
        "requirements": "Versand möglich ODER Abholung max 60 km",
    })
    l = _hit(sid)
    db.update_hit_ai(sid, l.key, True, "Levo", "gut", "unbekannt", req="unklar")
    assert ai.apply_platform_shipping(l.key, "nein") == {sid}
    h = db.hits_for_search(sid, include_hidden=True)[0]
    assert h["ai_relevant"] is None
    assert h["ship_flag"] == "nein"
