"""Entwürfe: K.-o.-Regeln und Pareto-Front."""

from fastapi.testclient import TestClient

from fundus import db, views
from fundus.models import Listing


def _o(pay, value, ko=None):
    return {"pay": pay, "value": value, "ko": ko, "front": False}


def test_pareto_front():
    cheap, mid, dominated, best = _o(100, 150), _o(200, 300), _o(250, 280), _o(400, 420)
    bargain = {**_o(20, 900), "cheap_risk": True}
    warned = _o(20, 900, "Verkäufer fragwürdig")
    offers = [cheap, mid, dominated, best, bargain, warned]
    views.pareto(offers)
    assert [o["front"] for o in offers] == [True, True, False, True, True, False]


def test_ko_reasons():
    assert views.ko_reason({}, 30, 100) is None
    assert views.ko_reason({"trust_level": "warn"}, 30, 100) == "Verkäufer fragwürdig"
    assert views.ko_reason({"ai_req": "nein"}, 90, 100) == "Anforderung nicht erfüllt"
    assert views.ko_reason({"reserved": 1}, 90, 100) == "reserviert"
    assert views.ko_reason({}, 90, 100) is None


def test_drafts_page_renders():
    from fundus.web import app as webapp
    sid = db.save_search({"query": "trust bar"})
    for i, p in enumerate((200, 250, 300, 350)):
        l = Listing(platform="tutti", external_id=str(i), title=f"Trust Bar {i}", url=f"https://x/{i}", price=p)
        db.upsert_listing(l, "ok", [])
        db.add_hit(sid, l.key, False)
        db.update_hit_ai(sid, l.key, True, "Bar", "gut")
    from fundus import scoring
    scoring.rescore_search(sid)
    d = views.build(sid)
    assert d["counts"]["open"] == 4 and d["counts"]["front"] >= 1
    with TestClient(webapp.app) as client:
        page = client.get(f"/search/{sid}").text
        assert "Beste Angebote" in page and "Alle Angebote als Liste" in page and "Gebraucht ab" in page
        assert "Preis-Wert-Karte" in client.get(f"/search/{sid}/analytics").text
        assert client.get(f"/search/{sid}/neu-kaufen").status_code == 200
        assert "Was suchst du?" in client.get("/neue-suche").text


def test_auction_is_not_a_lure():
    """Ricardo-Auktion mit tiefem aktuellem Gebot (MacBook «mehr Power für dich», 257 CHF bei 17 Geboten)."""
    from fundus.trust import bidding, listing_price
    auction = {"auction": 1, "bid_price": 257, "price": 257, "bids": 17}
    assert bidding(auction) and listing_price(auction) == 257
    assert views.ko_reason(auction, 260, 988) is None
    with_buy_now = {"auction": 1, "bid_price": 257, "price": 900, "bids": 17}   # sicher zu haben für 900
    assert not bidding(with_buy_now) and listing_price(with_buy_now) == 900
    assert views.ko_reason({"price": 257}, 260, 988) is None


def test_search_order_by_drag():
    from fastapi.testclient import TestClient
    from fundus.web import app as webapp
    a, b, c = (db.save_search({"query": q}) for q in ("alpha", "beta", "gamma"))
    assert [s["id"] for s in db.list_searches()] == [c, b, a]       # neue Suchen oben
    with TestClient(webapp.app) as client:
        assert client.post("/searches/order", json={"ids": [a, c, b, 999]}).json() == {"ok": True}
        assert [s["id"] for s in db.list_searches()] == [a, c, b]
        page = client.get("/").text
    assert page.index(f'data-id="{a}"') < page.index(f'data-id="{c}"') < page.index(f'data-id="{b}"')
    d = db.save_search({"query": "delta"})
    assert db.list_searches()[0]["id"] == d                           # neue Suche wieder ganz oben


def test_groups_by_drag():
    """Übersicht: Suche in eine Gruppe ziehen, herausziehen; eine Gruppe mit nur einer Suche ist trotzdem sichtbar."""
    from fastapi.testclient import TestClient
    from fundus.web import app as webapp
    a, b = (db.save_search({"query": q}) for q in ("alpha", "beta"))
    with TestClient(webapp.app) as client:
        client.post("/searches/order", json={"groups": {str(a): "Wahl", str(b): ""}})
        page = client.get("/").text
        assert 'data-group="Wahl"' in page
        assert page.index('data-group="Wahl"') < page.index(f'data-id="{a}"')
        client.post("/searches/order", json={"ids": [b, a], "groups": {str(a): ""}})
        assert 'class="ov-grp"' not in client.get("/").text
    assert db.get_search(a)["group_name"] is None


def test_group_sheet_create_edit_dissolve():
    """Gruppen-Blatt: anlegen mit Auswahl, umbenennen und Mitglieder ändern in einem Schritt, auflösen."""
    from fastapi.testclient import TestClient
    from fundus.web import app as webapp
    a, b, c = (db.save_search({"query": q}) for q in ("alpha", "beta", "gamma"))
    g = lambda i: db.get_search(i)["group_name"]
    with TestClient(webapp.app) as client:
        client.post("/groups", json={"old": "", "name": "Kite", "ids": [a, b]})
        assert (g(a), g(b), g(c)) == ("Kite", "Kite", None)
        client.post("/groups", json={"old": "kite", "name": "Kitebar", "ids": [b, c]})   # a fällt heraus, c kommt dazu
        assert (g(a), g(b), g(c)) == (None, "Kitebar", "Kitebar")
        assert 'data-group="Kitebar"' in client.get("/").text
        client.post("/groups", json={"old": "Kitebar", "name": "", "ids": []})
        assert (g(a), g(b), g(c)) == (None, None, None)


def test_groups_and_gemini_export():
    """Entweder-oder-Gruppe: Mitglieder stehen beieinander, gemeinsame Bestenliste, ein Text für Gemini."""
    from fundus import scoring
    ids = []
    for q, group in (("sensor bar drei", "Kitebar"), ("anderes", None), ("sensor bar vier", "kitebar")):
        sid = db.save_search({"query": q, "group_name": group})
        ids.append(sid)
        for i, p in enumerate((200, 250, 300, 350)):
            l = Listing(platform="tutti", external_id=f"{sid}-{i}", title=f"{q} {i}", url=f"https://x/{sid}/{i}", price=p)
            db.upsert_listing(l, "ok", [])
            db.add_hit(sid, l.key, False)
            db.update_hit_ai(sid, l.key, True, "passt", "gut", "ja")
        scoring.rescore_search(sid)
    rows = [(s, views.build(s["id"])) for s in db.list_searches()]
    blocks = views.grouped(rows)
    group = next(b for b in blocks if b["name"])
    assert sorted(group["ids"]) == sorted([ids[0], ids[2]]) and group["best"]       # Gross-/Kleinschreibung egal
    assert {o["search"] for o in group["best"]} <= {"sensor bar drei", "sensor bar vier"}
    assert len(blocks) == 2
    text = views.gemini_prompt([ids[0], ids[2]])
    assert "entweder–oder" in text and "=== sensor bar drei ===" in text and "https://x/" in text and "Endpreis" in text
    with TestClient(__import__("fundus.web.app", fromlist=["app"]).app) as client:
        page = client.get("/").text
        assert "ov-grp" in page and "für Gemini kopieren" in page
        assert client.get(f"/api/gemini?ids={ids[1]}").text.startswith("Analysiere diese Inserate")


def test_overview_is_cached_until_data_changes():
    """Eine Auswertung gilt, bis sich an IHRER Suche, deren Treffern oder Inseraten etwas ändert – andere Suchen und
    belanglose Schreibvorgänge (z.B. der Meldungs-Abruf der App) lassen sie stehen."""
    sid, other = db.save_search({"query": "x"}), db.save_search({"query": "y"})
    a, b = views.build(sid), views.build(other)
    assert views.build(sid) is a                    # gleicher Datenstand: aus dem Zwischenspeicher
    db.kv_set("app_seen", "1")
    assert views.build(sid) is a and views.build(other) is b

    l = Listing(platform="tutti", external_id="1", title="x eins", url="https://x/1", price=100)
    db.upsert_listing(l, "ok", [])
    assert views.build(sid) is a                    # Inserat ohne Treffer: gehört noch zu keiner Suche
    db.add_hit(sid, l.key, True)
    a2 = views.build(sid)
    assert a2 is not a and views.build(other) is b  # neuer Treffer: nur diese Suche neu
    db.update_listing_price(l.key, 90)
    a3 = views.build(sid)
    assert a3 is not a2 and views.build(other) is b # Preis des Inserats geändert
    assert db.mark_seen(sid) == 1
    a4 = views.build(sid)
    assert a4 is not a3
    assert db.mark_seen(sid) == 0 and views.build(sid) is a4   # nichts mehr neu: nichts geschrieben
    db.save_search({"query": "y", "max_price": 50}, other)
    assert views.build(other) is not b and views.build(sid) is a4
    b2 = views.build(other)
    db.geo_put("irgendwo|CH", 47.5, 8.7, 12)        # Orte/Fahrzeiten gelten für alle Suchen
    assert views.build(sid) is not a4 and views.build(other) is not b2


def test_refresh_rebuilds_only_stale_searches():
    sid, other = db.save_search({"query": "x"}), db.save_search({"query": "y"})
    assert views.refresh() == 2 and views.refresh() == 0
    db.set_search_active(sid, False)
    assert views.refresh() == 1
    rows = views.build_all(db.list_searches())
    assert [s["id"] for s, _ in rows] == [s["id"] for s in db.list_searches()]
    db.delete_search(other)
    views.refresh()
    assert other not in views._built



def test_fold_rows_and_groups():
    """Übersicht: Gruppen-Auswahl & Server-Status überlebt Neuladen und Umbenennen der Gruppe."""
    from fastapi.testclient import TestClient
    from fundus.web import app as webapp
    a, b = (db.save_search({"query": q}) for q in ("alpha", "beta"))
    with TestClient(webapp.app) as client:
        client.post("/groups", json={"old": "", "name": "Wahl", "ids": [b]})
        assert client.post("/overview/fold", json={"search": a, "folded": True}).json() == {"ok": True}
        client.post("/overview/fold", json={"group": "Wahl", "folded": True})
        page = client.get("/").text
        assert f'data-id="{a}"' in page
        assert f'data-id="{b}"' in page
        assert 'data-group="Wahl"' in page and 'data-tab="g:wahl"' in page
        client.post("/groups", json={"old": "wahl", "name": "Auswahl", "ids": [b]})
        renamed = client.get("/").text
        assert 'data-group="Auswahl"' in renamed and 'data-tab="g:auswahl"' in renamed
        client.post("/overview/fold", json={"search": a, "folded": False})
        assert client.post("/overview/fold", json={"folded": True}).status_code == 400
    assert db.folded() == {"s": set(), "g": {"auswahl"}}


def test_mark_seen_single_and_group():
    from fastapi.testclient import TestClient
    from fundus.web import app as webapp

    a, b, c = (db.save_search({"query": q}) for q in ("eins", "zwei", "drei"))
    for idx, sid in enumerate((a, b, c)):
        l = Listing(platform="tutti", external_id=f"new-{idx}", title=f"Item {idx}", url=f"https://x/{idx}", price=100)
        db.upsert_listing(l, "ok", [])
        db.add_hit(sid, l.key, True)
    with TestClient(webapp.app) as client:
        resp = client.post("/overview/mark-seen", json={"ids": [a, b]})
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
    by_id = {s["id"]: s for s in db.list_searches()}
    assert by_id[a]["unseen"] == 0 and by_id[b]["unseen"] == 0 and by_id[c]["unseen"] == 1


def test_gemini_prompt_large_group_includes_all_products():
    from fundus import scoring

    sids = []
    long_desc = "Sehr gepflegtes Modell mit viel Zubehör, kaum benutzt, sauber gelagert. " * 12
    for g_idx in range(5):
        sid = db.save_search({"query": f"Produkt {g_idx + 1}", "group_name": "Vergleich"})
        sids.append(sid)
        for i in range(15):
            l = Listing(
                platform="tutti",
                external_id=f"g{g_idx}-{i}",
                title=f"Produkt {g_idx + 1} Angebot {i}",
                url=f"https://x/g{g_idx}/{i}",
                price=200 + i * 20,
                description_full=long_desc,
            )
            db.upsert_listing(l, "ok", [])
            db.add_hit(sid, l.key, False)
            db.update_hit_ai(sid, l.key, True, "Gutes Angebot laut Text", "gut", "ja")
        scoring.rescore_search(sid)
    text = views.gemini_prompt(sids)
    assert len(text) < 26_000
    for g_idx in range(5):
        assert f"=== Produkt {g_idx + 1} ===" in text
        assert f"Produkt {g_idx + 1} Angebot 0" in text
