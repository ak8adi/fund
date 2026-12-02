"""Gebiet einer Suche: Umkreis, Strecke, und wie es mit «nur Versand» zusammenspielt."""

from fundus import area, db, delivery

WINTERTHUR, ZUERICH, GRABS, BUCHS_SG, BERN = (47.4988, 8.7237), (47.3769, 8.5417), (47.1825, 9.4439), (47.1671, 9.4773), (46.948, 7.4474)


def _geo(place, pos, country="CH"):
    db.geo_put(delivery._key(place, country), *pos, None)


def test_distances():
    assert 18 < area.km(WINTERTHUR, ZUERICH) < 22
    line = [WINTERTHUR, (47.33, 9.10), GRABS]
    assert area.km_to_line(BUCHS_SG, line) < 5 and area.km_to_line(BERN, line) > 100


def _setup(monkeypatch):
    for p, pos in (("Winterthur", WINTERTHUR), ("8001 Zürich", ZUERICH), ("Grabs", GRABS), ("9470 Buchs SG", BUCHS_SG), ("3011 Bern", BERN)):
        _geo(p, pos)
    db.kv_set("route:winterthur|grabs", '[[47.4988, 8.7237], [47.33, 9.10], [47.1825, 9.4439]]')


def test_verdict_rules(monkeypatch):
    _setup(monkeypatch)
    near = {"near_km": 30, "near_place": "Winterthur"}
    pickup_zh = {"location": "8001 Zürich", "platform": "tutti", "ship_flag": "nein"}
    pickup_bern = {"location": "3011 Bern", "platform": "tutti", "ship_flag": "nein"}
    ship_bern = {"location": "3011 Bern", "platform": "tutti", "ship_flag": "ja"}
    on_route = {"location": "9470 Buchs SG", "platform": "tutti", "ship_flag": "nein"}
    # nur in der Nähe
    r = area.for_search(near)
    assert area.verdict(near, r, pickup_zh) is None
    assert area.verdict(near, r, ship_bern) == "ausserhalb des Gebiets"
    # Versand oder in der Nähe: Abholung in Zürich ja, Abholung in Bern nein, Versand aus Bern ja
    both = {**near, "require_shipping": 1}
    r = area.for_search(both)
    assert area.verdict(both, r, pickup_zh) is None and area.verdict(both, r, ship_bern) is None
    assert area.verdict(both, r, pickup_bern) == "ausserhalb des Gebiets"
    assert not area.rejects_pickup(both) and area.rejects_pickup({"require_shipping": 1})
    # entlang der Strecke nach Grabs
    route = {**near, "route_to": "Grabs", "route_km": 8}
    r = area.for_search(route)
    assert area.verdict(route, r, on_route) is None and area.verdict(near, area.for_search(near), on_route)
    # unbekannter Ort: wird nachgeschlagen, bis dahin nicht oben
    assert area.verdict(near, area.for_search(near), {"location": "Nirgendwo", "platform": "tutti"}) == "Ort wird noch nachgeschlagen"


def test_multi_city_area_and_auto_routes():
    PFAEFFIKON_SZ = (47.2022, 8.7793)
    for p, pos in (
        ("Winterthur", WINTERTHUR),
        ("Zürich", ZUERICH),
        ("8001 Zürich", ZUERICH),
        ("Grabs", GRABS),
        ("9470 Buchs SG", BUCHS_SG),
        ("8808 Pfäffikon SZ", PFAEFFIKON_SZ),
        ("3011 Bern", BERN),
    ):
        _geo(p, pos)
    db.kv_set("route:winterthur|zürich", "[[47.4988, 8.7237], [47.3769, 8.5417]]")
    db.kv_set("route:winterthur|grabs", "[[47.4988, 8.7237], [47.33, 9.10], [47.1825, 9.4439]]")
    db.kv_set("route:zürich|grabs", "[[47.3769, 8.5417], [47.2022, 8.7793], [47.1825, 9.4439]]")

    assert area.parse_places("Winterthur, Zürich; Grabs\nWinterthur") == ["Winterthur", "Zürich", "Grabs"]
    assert area.places_for_search({"near_place": "Winterthur, Zürich", "route_to": "Grabs, zürich"}) == [
        "Winterthur",
        "Zürich",
        "Grabs",
    ]

    multi = {"near_km": 10, "near_place": "Winterthur, Zürich, Grabs", "route_km": 8}
    r = area.for_search(multi)
    assert r is not None
    assert len(r.centers) == 3
    assert len(r.lines) == 3
    assert area.verdict(multi, r, {"location": "8001 Zürich", "platform": "tutti", "ship_flag": "nein"}) is None
    assert area.verdict(multi, r, {"location": "9470 Buchs SG", "platform": "tutti", "ship_flag": "nein"}) is None
    assert area.verdict(multi, r, {"location": "8808 Pfäffikon SZ", "platform": "tutti", "ship_flag": "nein"}) is None
    assert area.verdict(multi, r, {"location": "3011 Bern", "platform": "tutti", "ship_flag": "nein"}) == "ausserhalb des Gebiets"


def test_ai_filter_prompt_and_long_note():
    from fundus import ai
    from fundus.models import Listing

    sid = db.save_search({
        "query": "Esstisch",
        "requirements": "Muss 130 bis 150 cm lang sein, ausziehbar, gerne Eiche massiv, kein Furnier",
    })
    search = db.get_search(sid)
    prompt = ai._facts_prompt(search, [{"key": "tutti:1", "title": "Esstisch Eiche"}])
    assert "KI-Filterung" in prompt
    assert "Muss 130 bis 150 cm lang sein" in prompt

    l = Listing(platform="tutti", external_id="1", title="Esstisch 120 cm", url="https://example.com/1", price=200)
    db.upsert_listing(l, "ok", [])
    db.add_hit(sid, l.key, False)
    long_note = "Nur 120 cm lang statt mindestens 130 cm, ausserdem laut Beschreibung nur furniertes Holz und nicht ausziehbar!!"
    assert len(long_note) > 80
    ai._store_facts(search, {
        "key": "tutti:1",
        "relevant": True,
        "reason": "Esstisch, aber zu kurz",
        "condition": "gut",
        "shipping": "nein",
        "req": "nein",
        "req_note": long_note,
    })
    hit = db.hits_for_search(sid, include_hidden=True)[0]
    assert hit["ai_relevant"] == 0
    assert hit["ai_req"] == "nein"
    assert hit["ai_req_note"] == long_note[:120]
    assert db.REQ_FAILED in hit["ai_reason"]


def test_search_form_ui_and_submit(monkeypatch):
    from fastapi.testclient import TestClient
    from fundus import runner
    from fundus.web.app import app

    for p, pos in (("Winterthur", WINTERTHUR), ("Zürich", ZUERICH), ("Grabs", GRABS)):
        _geo(p, pos)
    db.kv_set("route:winterthur|zürich", "[[47.4988, 8.7237], [47.3769, 8.5417]]")
    db.kv_set("route:winterthur|grabs", "[[47.4988, 8.7237], [47.1825, 9.4439]]")
    db.kv_set("route:zürich|grabs", "[[47.3769, 8.5417], [47.1825, 9.4439]]")
    monkeypatch.setattr(runner, "run_in_background", lambda *a, **k: None)

    client = TestClient(app)
    page = client.get("/neue-suche")
    assert page.status_code == 200
    assert "KI-Filterung" in page.text
    assert "Winterthur" in page.text
    assert "Zürich" in page.text
    assert "Grabs" in page.text
    assert "data-tag-field" in page.text
    assert "(höchstens 2, kommagetrennt)" not in page.text
    assert "Ausschliessen (kommagetrennt)" not in page.text

    resp = client.post(
        "/searches",
        data={
            "query": "Duotone Kite",
            "requirements": "Nur 9m, Jahrgang ab 2022, keine Reparaturen",
            "near": "1",
            "near_km": "25",
            "near_place": "Winterthur, Zürich, Grabs",
            "route_to": "",
            "route_km": "8",
            "alt_queries": "Duotone Evo, Evo SLS",
            "exclude": "defekt, bastler",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    saved = db.list_searches()[0]
    assert saved["near_place"] == "Winterthur, Zürich, Grabs"
    assert saved["route_to"] is None
    assert saved["alt_queries"] == ["Duotone Evo", "Evo SLS"]
    assert saved["exclude"] == "defekt, bastler"
    assert saved["exclude_words"] == ["defekt", "bastler"]


def test_group_picker_and_settings_ui(monkeypatch):
    from fastapi.testclient import TestClient
    from fundus import runner
    from fundus.web.app import app

    monkeypatch.setattr(runner, "run_in_background", lambda *a, **k: None)
    db.save_search({"query": "Duotone Trust Bar", "group_name": "Kitebar"})

    client = TestClient(app)
    page = client.get("/neue-suche")
    assert page.status_code == 200
    assert "data-group-picker" in page.text
    assert 'data-group="Kitebar"' in page.text
    assert 'class="g-ico"' in page.text
    assert '<datalist id="gruppen">' not in page.text

    resp = client.post(
        "/searches",
        data={"query": "Core Sensor 4", "group_name": "Kitebar"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert any(s["query"] == "Core Sensor 4" and s["group_name"] == "Kitebar" for s in db.list_searches())

    settings_page = client.get("/settings")
    assert settings_page.status_code == 200
    assert "data-time-field" in settings_page.text
    assert "Scan-Uhrzeiten" in settings_page.text
    assert 'download="Fund.apk"' in settings_page.text
    assert "Uhrzeiten (kommagetrennt" not in settings_page.text
