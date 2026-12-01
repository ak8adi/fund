from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from fundus import ai, auctions, db, icons, notify, scoring, views
from fundus.models import Listing
from fundus.web import app as webapp


def test_passive_search_gets_no_auction_alarms(monkeypatch):
    sid = db.save_search({"query": "sessel"})
    db.set_search_notify(sid, False, False)
    with db.connect() as c:
        c.execute("UPDATE searches SET market_price = 300 WHERE id = ?", (sid,))
    ends = datetime.now(timezone.utc) + timedelta(minutes=45)
    l = Listing(platform="ricardo", external_id="a99", title="Sessel", url="https://r/a99",
                price=50, bid_price=50, auction=True, bids=1, ends_at=ends)
    db.upsert_listing(l, "ok", [])
    db.add_hit(sid, l.key, False)
    db.update_hit_ai(sid, l.key, True, "passt", "gut", "ja")
    scoring.rescore_search(sid)

    assert db.auctions_to_watch() == []
    monkeypatch.setattr(auctions, "_refresh", lambda *a, **k: set())
    assert auctions.check() == 0
    assert db.take_urgent_notices() == []


def test_notify_top_hits_only_top3_or_front(monkeypatch):
    monkeypatch.setattr(notify, "_publish", lambda *a, **k: False)
    sid = db.save_search({"query": "macbook pro 16"})
    with db.connect() as c:
        c.execute("UPDATE searches SET market_price = 1200 WHERE id = ?", (sid,))
    # 9 Angebote: Median = 1000 -> Top 4 haben Score >= 65, aber nur Top 3 werden gemeldet
    for idx, price in enumerate((500, 550, 600, 650, 1000, 1100, 1200, 1300, 1400), 1):
        l = Listing(platform="tutti", external_id=str(idx), title=f"MacBook Pro 16 #{idx}",
                    url=f"https://x/{idx}", price=price, currency="CHF")
        db.upsert_listing(l, "ok", [])
        db.add_hit(sid, l.key, True)
        db.update_hit_ai(sid, l.key, True, "ok", "gut", "ja")
    scoring.rescore_search(sid)
    db.kv_set("app_seen", datetime.now(timezone.utc).isoformat(timespec="seconds"))

    notified = notify.notify_top_hits(sid)
    assert len(notified) == 3
    assert set(notified) == {"tutti:1", "tutti:2", "tutti:3"}
    # Die übrigen wurden still als erledigt markiert, damit sie nicht erneut geprüft werden
    assert notify.notify_top_hits(sid) == []


def test_manual_hide_learning_only_from_explicit_feedback():
    sid = db.save_search({"query": "sessel"})
    # Altlast: vorab ausgeblendeter Treffer ohne manual_feedback darf NICHT im Prompt landen
    l_old = Listing(platform="tutti", external_id="old1", title="Alter Bürostuhl", url="https://x/old1", price=40, currency="CHF")
    db.upsert_listing(l_old, "ok", [])
    db.add_hit(sid, l_old.key, False)
    db.hide_hit(sid, l_old.key)
    prompt_before = ai._facts_prompt(db.get_search(sid), [])
    assert "Alter Bürostuhl" not in prompt_before

    # Neues manuelles Ausblenden über die Web-Route -> wird gelernt
    l_new = Listing(platform="tutti", external_id="new1", title="Hässlicher Plastikhocker", url="https://x/new1", price=55, currency="CHF")
    db.upsert_listing(l_new, "ok", [])
    db.add_hit(sid, l_new.key, False)
    db.update_hit_ai(sid, l_new.key, True, "ok", "gut", "ja")
    with TestClient(webapp.app) as client:
        r = client.post(f"/search/{sid}/hide", data={"key": l_new.key})
        assert r.status_code == 200
    prompt_after = ai._facts_prompt(db.get_search(sid), [])
    assert "Hässlicher Plastikhocker" in prompt_after

    # Wieder einblenden entfernt es aus dem Feedback
    with TestClient(webapp.app) as client:
        client.post(f"/search/{sid}/restore", data={"key": l_new.key})
    assert "Hässlicher Plastikhocker" not in ai._facts_prompt(db.get_search(sid), [])


def test_slim_for_search_keeps_shortlist_and_ko_summary():
    sid = db.save_search({"query": "tisch"})
    with db.connect() as c:
        c.execute("UPDATE searches SET market_price = 500 WHERE id = ?", (sid,))
    for idx in range(25):
        l = Listing(platform="tutti", external_id=f"t{idx}", title=f"Tisch {idx}",
                    url=f"https://x/t{idx}", price=150 + idx * 10, currency="CHF")
        db.upsert_listing(l, "ok", [])
        db.add_hit(sid, l.key, False)
        db.update_hit_ai(sid, l.key, True, "ok", "gut", "ja")
    scoring.rescore_search(sid)
    v = views.build(sid)
    slim = views.slim_for_search(v)
    assert len(v["offers"]) == 25
    assert len(slim["offers"]) < len(v["offers"])
    assert "ko_summary" in slim and "timeline" not in slim


def test_icon_sanitizer_and_overview_routes():
    unsafe = '<svg viewBox="0 0 24 24" onload="alert(1)"><script>x()</script><path d="M4 7h16" onclick="bad()"/><foreignObject/></svg>'
    clean = icons.sanitize_svg(unsafe)
    assert clean is not None
    assert "<script" not in clean and "onload" not in clean and "onclick" not in clean and "foreignObject" not in clean
    assert '<path d="M4 7h16"' in clean

    sid = db.save_search({"query": "tisch", "group_name": "Wohnen"})
    with TestClient(webapp.app) as client:
        r = client.get("/")
        assert r.status_code == 200
        assert "icon-rail" in r.text
        assert 'data-tab="g:wohnen"' in r.text
        frag = client.get(f"/api/overview/offers/{sid}")
        assert frag.status_code == 200
