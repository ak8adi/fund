"""Tests für die universelle KI-Ausstattungs-Bewertung (ai_fair_chf / ai_spec) und Preis-Wert-Karte."""

import json

from fundus import ai, db, scoring, views
from fundus.config import get_config
from fundus.models import Listing


def test_fair_value_and_score_with_ai_spec():
    # M1 Pro Basis vs. M4 Max in derselben Suche (Such-Marktpreis 1566, Basis-Neupreis 2373)
    m1_pro = {
        "price": 800.0,
        "currency": "CHF",
        "ai_condition": "sehr gut",
        "ai_year": 2021,
        "ai_fair_chf": 950.0,
        "ai_spec": "M1 Pro · 16GB · 512GB · 2021",
    }
    m4_max = {
        "price": 1950.0,
        "currency": "CHF",
        "ai_condition": "sehr gut",
        "ai_year": 2024,
        "ai_fair_chf": 2900.0,
        "ai_spec": "M4 Max · 48GB · 1TB · 2024",
    }
    val_m1 = scoring.fair_value(m1_pro, market=1566.0, typical_year=2023, new_price=2373.0)
    val_m4 = scoring.fair_value(m4_max, market=1566.0, typical_year=2023, new_price=2373.0)

    # M4 Max wird NICHT am Basis-Neupreis 2373 gekappt
    assert val_m4 > 2900.0
    assert val_m1 < 1200.0

    fx = {"CHF": 1.0}
    sc_m1, reason_m1, _ = scoring.score_hit(m1_pro, 1566.0, fx, 2023, new_price=2373.0)
    sc_m4, reason_m4, _ = scoring.score_hit(m4_max, 1566.0, fx, 2023, new_price=2373.0)
    assert sc_m4 > sc_m1
    assert "fairem Wert" in reason_m4 and "M4 Max" in reason_m4
    assert "fairem Wert" in reason_m1 and "M1 Pro" in reason_m1


def test_cheap_risk_uses_specific_fair_value_when_available():
    sid = db.save_search({"query": "raspberry pi"})
    # Marktpreis hoch (z.B. 100 CHF durch Bundles/Pi 5)
    for i, p in enumerate((95, 100, 105)):
        l = Listing(platform="tutti", external_id=f"p{i}", title=f"Raspberry Pi 5 Bundle {i}", url=f"https://www.tutti.ch/de/vi/{800 + i}", price=p)
        db.upsert_listing(l, "ok", [])
        db.add_hit(sid, l.key, False)
        db.update_hit_ai(sid, l.key, True, "Pi 5", "sehr gut")
        db.update_hit_valuation(sid, l.key, 100.0, "Pi 5 · 8GB Bundle")

    pico = Listing(platform="tutti", external_id="pico", title="Raspberry Pi Pico RP2040", url="https://www.tutti.ch/de/vi/899", price=15)
    db.upsert_listing(pico, "ok", [])
    db.add_hit(sid, pico.key, False)
    db.update_hit_ai(sid, pico.key, True, "Pico", "neu")
    db.update_hit_valuation(sid, pico.key, 10.0, "Pi Pico RP2040")

    suspicious = Listing(platform="tutti", external_id="pi5cheap", title="Raspberry Pi 5 8GB NVMe", url="https://www.tutti.ch/de/vi/898", price=20)
    db.upsert_listing(suspicious, "ok", [])
    db.add_hit(sid, suspicious.key, False)
    db.update_hit_ai(sid, suspicious.key, True, "Pi 5", "sehr gut")
    db.update_hit_valuation(sid, suspicious.key, 100.0, "Pi 5 · 8GB + NVMe")

    scoring.rescore_search(sid)
    v = views.build(sid)
    by_k = {o["key"]: o for o in v["offers"]}
    assert by_k[pico.key]["cheap_risk"] is False
    assert by_k[pico.key]["spec"] == "Pi Pico RP2040"
    assert by_k[pico.key]["fair_est"] is True
    assert by_k[suspicious.key]["cheap_risk"] is True


def test_estimate_fair_values_is_price_blind_and_caches_across_searches(monkeypatch):
    cfg = get_config()
    cfg["ai"]["gemini_api_key"] = "test-key"

    s1 = db.save_search({"query": "MacBook Pro 16 M1"})
    s2 = db.save_search({"query": "Mac book pro 16 m"})

    mac = Listing(
        platform="kleinanzeigen", external_id="mb1", title="MacBook Pro 16 M1 Max 64GB 2TB 2021",
        url="https://www.kleinanzeigen.de/s-anzeige/mac/1-1-1", price=1234.0,
        description_full="64GB RAM, 2TB SSD, 32-Core GPU, guter Zustand.",
    )
    db.upsert_listing(mac, "ok", [])
    for sid in (s1, s2):
        db.add_hit(sid, mac.key, False)
        db.update_hit_ai(sid, mac.key, True, "MacBook Pro 16 M1 Max", "sehr gut", year=2021)

    seen_prompts = []

    def fake_gemini(prompt, system_instruction, api_key, **kwargs):
        seen_prompts.append(prompt)
        return [{"key": mac.key, "spec": "M1 Max · 64GB · 2TB · 2021", "fair_chf": 1650}]

    monkeypatch.setattr(ai, "_gemini_json", fake_gemini)

    done1 = ai.estimate_fair_values(s1)
    assert done1 == 1
    assert len(seen_prompts) == 1
    sent = json.loads(seen_prompts[0])
    assert "1234" not in seen_prompts[0]
    assert "price" not in sent["inserate"][0]

    # Überlappende zweite Suche übernimmt den Wert ohne erneuten API-Aufruf
    done2 = ai.estimate_fair_values(s2)
    assert done2 == 1
    assert len(seen_prompts) == 1

    v2 = views.build(s2)
    o2 = next(o for o in v2["offers"] if o["key"] == mac.key)
    assert o2["spec"] == "M1 Max · 64GB · 2TB · 2021"
    assert o2["fair_est"] is True
    assert o2["value"] > 1650


def test_fair_value_fallback_without_ai_fair():
    h = {"price": 700.0, "currency": "CHF", "ai_condition": "sehr gut", "ai_year": 2022}
    val = scoring.fair_value(h, market=1000.0, typical_year=2023, new_price=1500.0)
    # 1000 * (0.9 / 0.8) * 0.9 = 1012.5
    assert round(val, 2) == 1012.5
