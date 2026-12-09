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


def test_gemini_429_cooldown_skips_exhausted_model(monkeypatch):
    import httpx
    ai._model_cooldown.clear()
    tried: list[str] = []

    def fake_post(url, json=None, headers=None, timeout=60):
        model = url.split("/models/")[1].split(":")[0]
        tried.append(model)
        req = httpx.Request("POST", url)
        if model == "m-exhausted":
            return httpx.Response(429, request=req)
        return httpx.Response(200, request=req, json={"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]})

    monkeypatch.setattr(httpx, "post", fake_post)
    r1 = ai._gemini_json("hi", "sys", "key", models=("m-exhausted", "m-ok"))
    r2 = ai._gemini_json("hi", "sys", "key", models=("m-exhausted", "m-ok"))
    assert r1 == {"ok": True} and r2 == {"ok": True}
    assert tried == ["m-exhausted", "m-ok", "m-ok"]
    ai._model_cooldown.clear()


def test_advisor_apply_and_dismiss_action(monkeypatch):
    from fundus import runner
    get_config()["ai"]["gemini_api_key"] = "test-key"
    sid = db.save_search({"query": "raspberry pi"})
    started: list[list[int] | None] = []
    monkeypatch.setattr(runner, "run_in_background", lambda trig, ids=None: started.append(ids) or True)
    monkeypatch.setattr(ai, "start_background_evaluation", lambda s: None)

    def fake_gemini(prompt, sys_inst, key, models=None, **kw):
        return {
            "reply": "Raspi ist oft zu teuer. Gebrauchte Mini-PCs bieten viel mehr Leistung fürs Geld.",
            "questions": [{"q": "Für Home Assistant oder Basteln?", "options": ["Home Assistant", "GPIO Basteln"]}],
            "actions": [
                {
                    "id": "a1",
                    "type": "update_search",
                    "label": "Raspi-Suche schärfen",
                    "reason": "Ab Pi 4 mit 4GB+, ohne defekt",
                    "search_id": sid,
                    "params": {"alt_queries": ["Raspberry Pi 5"], "requirements": "mindestens Pi 4, 4GB RAM", "exclude": "defekt, gehäuse"},
                },
                {
                    "id": "a2",
                    "type": "add_search",
                    "label": "Mini-PC Alternativen ergänzen",
                    "reason": "Lenovo Tiny / HP Elitedesk oft stärker und günstiger",
                    "params": {"query": "Lenovo ThinkCentre Tiny", "max_price": 180, "group_name": "Mini-Server"},
                },
            ],
            "preferences": "Home-Assistant-Server",
            "summary": "Prüfe Raspi vs. Tiny Mini-PC",
        }

    monkeypatch.setattr(ai, "_gemini_json", fake_gemini)

    with TestClient(webapp.app) as client:
        r = client.post(f"/api/advisor/s:{sid}/chat", json={"message": "Was meinst du?", "question": ""})
        assert r.status_code == 200
        acts = r.json()["memory"]["last_actions"]
        assert len(acts) == 2

        a1 = client.post(f"/api/advisor/s:{sid}/apply-action", json={"action_id": "a1"})
        assert a1.status_code == 200 and a1.json()["ok"] is True
        upd = db.get_search(sid)
        assert "Raspberry Pi 5" in upd["alt_queries"]
        assert "4GB" in upd["requirements"]
        assert [sid] in started

        a2 = client.post(f"/api/advisor/s:{sid}/apply-action", json={"action_id": "a2"})
        assert a2.status_code == 200 and a2.json()["created_search_id"]
        new_s = db.get_search(a2.json()["created_search_id"])
        assert new_s["query"] == "Lenovo ThinkCentre Tiny"
        assert db.get_search(sid)["group_name"] == "Mini-Server"

        # Dismiss-Test auf verbleibender Aktion
        db.save_advisor_memory(f"s:{sid}", last_actions=[{"id": "x1", "type": "update_search", "label": "Test", "reason": "", "search_id": sid, "params": {"exclude": "kaputt"}}])
        dis = client.post(f"/api/advisor/s:{sid}/dismiss-action", json={"action_id": "x1"})
        assert dis.status_code == 200 and dis.json()["memory"]["last_actions"] == []


def test_advisor_new_search_draft_chat(monkeypatch):
    from fundus import runner
    get_config()["ai"]["gemini_api_key"] = "test-key"
    scans: list[list[int] | None] = []
    monkeypatch.setattr(runner, "run_in_background", lambda trig, ids=None: scans.append(ids) or True)
    monkeypatch.setattr(ai, "start_background_evaluation", lambda s: None)

    turn = {"n": 0}

    def fake_gemini(prompt, sys_inst, key, models=None, **kw):
        turn["n"] += 1
        if turn["n"] == 1:
            return {
                "reply": "Für Home Assistant ist ein gebrauchter Mini-PC oft stärker als ein Pi. Ich starte die Suche direkt – welches Budget?",
                "questions": [{"q": "Budget?", "options": ["bis 120 CHF", "bis 200 CHF"]}],
                "setup": {
                    "create": [{"query": "HP Elitedesk Mini", "exclude": "defekt", "requirements": "mindestens 8GB RAM"}],
                },
                "preferences": "Home Assistant",
                "summary": "Mini-PC Suche gestartet",
            }
        return {
            "reply": "Alles klar, Budget auf 120 CHF begrenzt.",
            "questions": [],
            "setup": {
                "update": [{"max_price": 120}],
            },
            "preferences": "Home Assistant, max 120 CHF",
            "summary": "Mini-PC bis 120 CHF",
        }

    monkeypatch.setattr(ai, "_gemini_json", fake_gemini)

    with TestClient(webapp.app) as client:
        page = client.get("/neue-suche").text
        assert 'data-advisor-new="1"' in page
        assert "Was suchst du?" in page

        r1 = client.post("/api/advisor/new/chat", json={"scope_key": "draft:abc1", "message": "Günstiger Server für Home Assistant"})
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["scope_key"].startswith("s:")
        assert len(d1["created_searches"]) == 1
        sid = d1["created_searches"][0]["id"]
        assert db.get_search(sid)["query"] == "HP Elitedesk Mini"
        assert [sid] in scans

        r2 = client.post("/api/advisor/new/chat", json={"scope_key": d1["scope_key"], "message": "bis 120 CHF", "question": "Budget?"})
        assert r2.status_code == 200
        assert db.get_search(sid)["max_price"] == 120
        msgs = db.list_advisor_messages(d1["scope_key"])
        assert any(m["role"] == "user" and m["content"] == "bis 120 CHF" for m in msgs)


def test_setup_no_blue_dot_and_pot_style_updater():
    with TestClient(webapp.app) as client:
        idx = client.get("/").text
        settings_html = client.get("/settings", headers={"User-Agent": "FundusApp/8"}).text
        assert "tab-update-dot" not in idx
        assert "update-status-line" in settings_html
        assert "ist bereits aktuell" in settings_html
        assert 'id="browser-apk-row"' not in settings_html
        assert settings_html.index("window.fundusIsDark =") < settings_html.index("window.fundusIsDark()")
        assert settings_html.index("window.fundusToast =") < settings_html.index("const hasNativeUpdater")


def test_model_info_and_advisor_persists_model_badge(monkeypatch):
    assert ai.model_info("gemini-3.1-pro-preview") == {
        "name": "gemini-3.1-pro-preview",
        "label": "Gemini 3.1 Pro",
        "is_pro": True,
        "tier": "Pro",
    }
    assert ai.model_info("gemini-3.5-flash") == {
        "name": "gemini-3.5-flash",
        "label": "Gemini 3.5 Flash",
        "is_pro": False,
        "tier": "Flash",
    }
    assert ai.model_info("gemini-3.5-flash-lite") == {
        "name": "gemini-3.5-flash-lite",
        "label": "Gemini 3.5 Flash-Lite",
        "is_pro": False,
        "tier": "Lite",
    }

    get_config()["ai"]["gemini_api_key"] = "test-key"
    sid = db.save_search({"query": "Duotone Trust Bar"})
    l = Listing(platform="tutti", external_id="m1", title="Trust Bar 2024", url="https://www.tutti.ch/de/vi/9001", price=280)
    db.upsert_listing(l, "ok", [])
    db.add_hit(sid, l.key, False)
    db.update_hit_ai(sid, l.key, True, "Top", "sehr gut", "ja")
    scoring.rescore_search(sid)

    seq = iter(["gemini-3.5-flash", "gemini-3.1-pro-preview"])

    def fake_gemini(prompt, sys_inst, key, models=None, **kw):
        ai._last_model_tls.model = next(seq)
        return {
            "briefing": "Solides Angebot.",
            "reply": "Mit Pro tief geprüft.",
            "questions": [],
            "preferences": "",
            "summary": "Ok",
        }

    monkeypatch.setattr(ai, "_gemini_json", fake_gemini)
    with TestClient(webapp.app) as client:
        r1 = client.post(f"/api/advisor/s:{sid}/briefing").json()
        assert r1["model"]["name"] == "gemini-3.5-flash"
        assert r1["model"]["is_pro"] is False
        assert r1["messages"][-1]["model_label"] == "Gemini 3.5 Flash"

        r2 = client.post(f"/api/advisor/s:{sid}/chat", json={"message": "Details bitte"}).json()
        assert r2["model"]["name"] == "gemini-3.1-pro-preview"
        assert r2["model"]["is_pro"] is True
        assert r2["messages"][-1]["model_label"] == "Gemini 3.1 Pro"
        assert r2["messages"][-1]["model_is_pro"] is True

        html = client.get(f"/search/{sid}").text
        assert '<details class="ai-req-details ai-advisor-details ai-advisor-card"' in html
        assert '<details class="ai-req-details ai-advisor-details ai-advisor-card" open' not in html
        assert "★ Pro · Gemini 3.1 Pro" in html
        assert "Gemini 3.5 Flash · kein Pro" in html


def test_compact_ai_ui_collapsed_defaults():
    get_config()["ai"]["gemini_api_key"] = "test-key"
    sid = db.save_search({
        "query": "Charlie Crane Levo",
        "group_name": "Babywippe",
        "requirements": "inkl. Spielbogen in Buche, gepflegter Zustand, kein Nussbaum",
    })
    db.save_group_settings("Babywippe", "Versand möglich oder max 60 km ab Winterthur, sehr guter Zustand")

    with TestClient(webapp.app) as client:
        search_html = client.get(f"/search/{sid}").text
        assert '<div class="ai-strip-group">' in search_html
        assert '<details class="ai-req-details">' in search_html
        assert '<details class="ai-req-details" open' not in search_html
        assert '<details class="ai-req-details ai-advisor-details ai-advisor-card"' in search_html
        assert '<details class="ai-req-details ai-advisor-details ai-advisor-card" open' not in search_html
        assert "KI-Suchkriterien" in search_html
        assert "KI-Kaufberater" in search_html

        index_html = client.get("/").text
        assert "KI-Suchkriterien (Gruppe)" in index_html
        assert '<details class="ai-req-details">' in index_html
        assert '<details class="ai-req-details" open' not in index_html
        assert '<details class="ai-req-details ai-advisor-details ai-advisor-card"' in index_html
        assert '<details class="ai-req-details ai-advisor-details ai-advisor-card" open' not in index_html
        assert "KI-Kaufberater" in index_html

        new_html = client.get("/neue-suche").text
        assert '<div id="new-manual-pane">' in new_html
        assert 'id="new-ai-pane" data-advisor-scope=' in new_html and 'hidden>' in new_html
