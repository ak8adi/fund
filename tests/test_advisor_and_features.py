"""Tests für Favoriten, Entdecken-Ansicht, Gruppen-KI-Filterung, Bundle-Regel, [hidden]-CSS und lernenden KI-Berater."""

from pathlib import Path
from fastapi.testclient import TestClient

from fundus import advisor, ai, db, scoring, views
from fundus.config import get_config
from fundus.models import Listing
from fundus.web import app as webapp


def test_hidden_css_rule_present():
    css = Path(__file__).resolve().parent.parent / "fundus" / "web" / "static" / "style.css"
    assert "[hidden] { display: none !important; }" in css.read_text(encoding="utf-8")


def test_bundle_prompt_allows_product_bundles():
    sid = db.save_search({"query": "Bugaboo Fox 5 Kinderwagen"})
    search = db.get_search(sid)
    prompt = ai._facts_prompt(search, [{"key": "tutti:1", "title": "Bugaboo Fox 5 komplett mit Babyschale & Fusssack"}])
    assert "Bundle" in prompt or "Bundles" in prompt
    assert "IMMER relevant = true" in prompt


def test_favorites_toggle_and_ai_prompt():
    sid = db.save_search({"query": "Holzstuhl"})
    l = Listing(platform="tutti", external_id="fav1", title="Schlichter Eichenstuhl", url="https://x/fav1", price=120)
    db.upsert_listing(l, "ok", [])
    db.add_hit(sid, l.key, False)

    with TestClient(webapp.app) as client:
        r1 = client.post(f"/search/{sid}/favorite", json={"key": l.key})
        assert r1.status_code == 200 and r1.json()["favorite"] is True
        prompt = ai._facts_prompt(db.get_search(sid), [{"key": l.key, "title": l.title}])
        assert "Favoriten" in prompt and l.title in prompt
        r2 = client.post(f"/search/{sid}/favorite", json={"key": l.key})
        assert r2.status_code == 200 and r2.json()["favorite"] is False


def test_discover_endpoint_and_default_view():
    sid = db.save_search({"query": "Esstisch"})
    for i, p in enumerate((200, 350, 500)):
        l = Listing(platform="tutti", external_id=f"d{i}", title=f"Esstisch {i}", url=f"https://x/d{i}", price=p)
        db.upsert_listing(l, "ok", [])
        db.add_hit(sid, l.key, False)
        db.update_hit_ai(sid, l.key, True, "Tisch", "sehr gut", "nein")
    scoring.rescore_search(sid)

    with TestClient(webapp.app) as client:
        html = client.get(f"/search/{sid}").text
        assert 'data-mode="deals"' in html
        assert 'data-mode="discover"' in html
        assert 'id="vw-discover-pane" class="sl" hidden' in html
        assert 'id="open-edit-btn"' in html
        assert "Sets/Bundles erlauben" not in html
        disc = client.get(f"/api/search/{sid}/discover")
        assert disc.status_code == 200
        offers = disc.json()["offers"]
        assert len(offers) == 3


def test_group_requirements_inheritance(monkeypatch):
    monkeypatch.setattr(ai, "start_background_evaluation", lambda sid: None)
    a = db.save_search({"query": "Duotone Trust Bar"})
    b = db.save_search({"query": "Core Sensor 4", "requirements": "nur 24m Leinen"})

    with TestClient(webapp.app) as client:
        resp = client.post("/groups", json={
            "old": "",
            "name": "Kitebar",
            "ids": [a, b],
            "requirements": "mindestens 2022, keine Risse",
        })
        assert resp.status_code == 200 and resp.json()["ok"] is True

    eff_a = db.effective_requirements(db.get_search(a))
    eff_b = db.effective_requirements(db.get_search(b))
    assert "mindestens 2022" in eff_a
    assert "mindestens 2022" in eff_b and "nur 24m Leinen" in eff_b


def test_advisor_briefing_chat_and_memory(monkeypatch):
    get_config()["ai"]["gemini_api_key"] = "test-key"
    sid = db.save_search({"query": "Duotone Trust Bar", "group_name": "Kitebar"})
    db.save_group_settings("Kitebar", "ab 2022")
    l = Listing(platform="tutti", external_id="k1", title="Trust Bar 2023", url="https://x/k1", price=280)
    db.upsert_listing(l, "ok", [])
    db.add_hit(sid, l.key, False)
    db.update_hit_ai(sid, l.key, True, "Top Zustand", "sehr gut", "ja")
    scoring.rescore_search(sid)

    calls = []

    def fake_gemini(prompt, sys_inst, key, models=None, **kw):
        calls.append(models)
        if not db.list_advisor_messages("g:kitebar"):
            return {
                "briefing": "2023er Trust Bar für 280 CHF ist stark.",
                "questions": [{"q": "Welche Leinenlänge?", "options": ["22m", "24m"]}],
                "preferences": "ab Jahrgang 2022",
                "summary": "Sweet Spot 250-300 CHF",
            }
        return {
            "reply": "Alles klar, ich filtere auf 24m Leinen ab 2022.",
            "questions": [],
            "preferences": "ab Jahrgang 2022, zwingend 24m Leinen",
            "summary": "Sucht 24m Trust Bar ab 2022",
        }

    monkeypatch.setattr(ai, "_gemini_json", fake_gemini)

    with TestClient(webapp.app) as client:
        r1 = client.post("/api/advisor/g:kitebar/briefing")
        assert r1.status_code == 200 and r1.json()["ok"] is True
        assert "280 CHF" in r1.json()["memory"]["last_briefing"]
        assert r1.json()["memory"]["last_questions"][0]["q"] == "Welche Leinenlänge?"

        r2 = client.post("/api/advisor/g:kitebar/chat", json={"message": "24m Leinen bitte"})
        assert r2.status_code == 200 and r2.json()["ok"] is True
        assert "24m Leinen" in r2.json()["memory"]["preferences"]
        assert calls[0] == ai.MODELS_PRO

        # Gelernte Präferenzen fliessen direkt in künftige Scan-Prompts ein
        prompt = ai._facts_prompt(db.get_search(sid), [{"key": "tutti:2", "title": "Trust Bar 22m"}])
        assert "zwingend 24m Leinen" in prompt


def test_sparkle_toast_css_and_friendly_gemini_error():
    import httpx
    static_dir = Path(__file__).resolve().parent.parent / "fundus" / "web" / "static"
    style_css = (static_dir / "style.css").read_text(encoding="utf-8")
    views_css = (static_dir / "views.css").read_text(encoding="utf-8")
    assert "width: 16px !important;" in style_css
    assert ".vw svg:not(.ai-sparkle)" in views_css

    req = httpx.Request("POST", "https://generativelanguage.googleapis.com/v1beta/models/gemini-test:generateContent")
    resp = httpx.Response(429, request=req)
    exc = httpx.HTTPStatusError("429 Too Many Requests", request=req, response=resp)
    msg = ai._friendly_gemini_error(exc)
    assert "429" in msg
    assert "generativelanguage.googleapis.com" not in msg
