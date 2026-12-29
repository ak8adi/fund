"""Lokales Gold-Set (~70 anonymisierte reale Grenzfälle) für Scoring, Matching,
Survivorship-Bias, ai_fair_chf-Leitplanken, Feedback-Lernen, Drosselung und Top-3-Delta-Push."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from fundus import ai, db, matching, notify, runner, scoring
from fundus.adapters import Adapter, BlockedError
from fundus.config import get_config
from fundus.models import Listing

FX = {"CHF": 1.0, "EUR": 0.94}
HOME = {"home_country": "CH", "addresses": ["CH", "DE"], "shipping_estimate_chf": {"CH": 0, "DE": 7}}
NOW = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)


def _ts(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).isoformat(timespec="seconds")


# ---------- 1. Defekt-/Negations-Grenzfälle (15 Fälle) ----------

@pytest.mark.parametrize(
    "hit,search,expected",
    [
        ({"title": "Laptop 16 Displaybruch"}, None, True),
        ({"title": "Laptop 16 mit iCloud-Sperre"}, None, True),
        ({"title": "Notebook für Bastler"}, None, True),
        ({"title": "Laptop Tastatur defekt"}, None, True),
        ({"title": "Laptop nach Wasserschaden"}, None, True),
        ({"title": "Telefono non funzionante per ricambi"}, None, True),
        ({"title": "Laptop cracked screen not working"}, None, True),
        ({"title": "Dator vattenskadad trasig"}, None, True),
        ({"title": "Laptop", "ai_condition": "defekt"}, None, True),
        ({"title": "Laptop", "description_full": "Streifen im Display"}, None, True),
        ({"title": "Laptop gepflegt, kein Defekt"}, None, False),
        ({"title": "Laptop ohne Schäden"}, None, False),
        ({"title": "Laptop frei von Mängeln"}, None, False),
        ({"title": "LaptopDisplay nicht defekt, guter Zustand"}, None, False),
        ({"title": "Laptop Displaybruch für Bastler"}, {"query": "laptop defekt bastler"}, False),
    ],
)
def test_goldset_defective_detection(hit, search, expected):
    assert scoring.is_defective(hit, search) is expected


# ---------- 2. Platzhalterpreis-Grenzfälle (8 Fälle) ----------

@pytest.mark.parametrize(
    "hit,reference,expected",
    [
        ({"price": 1.0, "currency": "CHF"}, 40.0, True),
        ({"price": 1.0, "currency": "EUR"}, 100.0, True),
        ({"price": 0.5, "currency": "CHF"}, 25.0, True),
        ({"price": 15.0, "ai_reason": "Preis ist Platzhalter im Inserat"}, 40.0, True),
        ({"price": 20.0, "ai_reason": "Offenbar Symbolpreis / VB"}, 80.0, True),
        ({"price": 1.0, "currency": "CHF"}, 10.0, False),      # günstiger Artikel, Referenz < 15
        ({"price": 5.0, "currency": "CHF", "ai_reason": "Mini-Board neu"}, 40.0, False),
        ({"price": 12.0, "currency": "CHF", "ai_reason": "Zubehörpaket komplett"}, 40.0, False),
    ],
)
def test_goldset_placeholder_prices(hit, reference, expected):
    assert scoring.is_placeholder_price(hit, reference=reference) is expected


# ---------- 3. Survivorship-Bias-Marktpreis (8 Fälle) ----------

def test_goldset_market_price_fast_sold_beats_stale_listings():
    # 3 teure Ladenhüter (> 60 Tage offen, Gewicht 0.25 each = 0.75) vs. 1 schneller Verkauf (< 14 Tage, Gewicht 2.0)
    hits = [
        {"ai_relevant": 1, "price": 1000, "currency": "CHF", "posted_at": _ts(90)},
        {"ai_relevant": 1, "price": 1050, "currency": "CHF", "posted_at": _ts(75)},
        {"ai_relevant": 1, "price": 1100, "currency": "CHF", "posted_at": _ts(65)},
        {"ai_relevant": 1, "price": 600, "currency": "CHF", "posted_at": _ts(10), "gone_at": _ts(3)},
    ]
    mp = scoring.market_price(hits, FX, now=NOW)
    assert mp == 600


def test_goldset_market_price_mixed_ages_lower_than_unweighted():
    # 4 offene Ladenhüter (> 30d, Gewicht 0.35 = 1.4 total) + 2 schnelle Verkäufe (< 14d, Gewicht 2.0 = 4.0 total)
    hits = [
        {"ai_relevant": 1, "price": 1200, "currency": "CHF", "posted_at": _ts(45)},
        {"ai_relevant": 1, "price": 1200, "currency": "CHF", "posted_at": _ts(40)},
        {"ai_relevant": 1, "price": 1200, "currency": "CHF", "posted_at": _ts(38)},
        {"ai_relevant": 1, "price": 1200, "currency": "CHF", "posted_at": _ts(35)},
        {"ai_relevant": 1, "price": 800, "currency": "CHF", "posted_at": _ts(12), "gone_at": _ts(5)},
        {"ai_relevant": 1, "price": 850, "currency": "CHF", "posted_at": _ts(9), "gone_at": _ts(2)},
    ]
    assert scoring.market_price(hits, FX, now=NOW) == 850


def test_goldset_market_price_unsold_expired_auction_downweighted():
    ends = _ts(2)
    unsold = {"ai_relevant": 1, "price": 2000, "bid_price": 1800, "currency": "CHF",
              "auction": 1, "bids": 0, "ends_at": ends, "gone_at": ends}
    assert scoring._market_weight(unsold, NOW) == 0.5
    hits = [
        unsold,
        {"ai_relevant": 1, "price": 900, "currency": "CHF", "posted_at": _ts(5)},
        {"ai_relevant": 1, "price": 950, "currency": "CHF", "posted_at": _ts(4)},
    ]
    assert scoring.market_price(hits, FX, now=NOW) == 950


def test_goldset_market_price_gone_mid_and_long_durations():
    assert scoring._market_weight({"posted_at": _ts(20), "gone_at": _ts(2)}, NOW) == 1.3   # 18d
    assert scoring._market_weight({"posted_at": _ts(50), "gone_at": _ts(5)}, NOW) == 0.8   # 45d
    assert scoring._market_weight({"posted_at": _ts(20)}, NOW) == 0.75                     # offen 20d
    assert scoring._market_weight({"posted_at": _ts(45)}, NOW) == 0.35                     # offen 45d
    assert scoring._market_weight({"posted_at": _ts(90)}, NOW) == 0.25                     # offen 90d


def test_goldset_market_price_without_timestamps_matches_standard_median():
    hits = [{"ai_relevant": 1, "price": p, "currency": "CHF"} for p in (100, 120, 140, 200)]
    assert scoring.market_price(hits, FX, now=NOW) == 130


def test_goldset_market_price_ignores_dups_and_estimated_sets_and_defects():
    hits = [
        {"ai_relevant": 1, "price": 100, "currency": "CHF"},
        {"ai_relevant": 1, "price": 110, "currency": "CHF"},
        {"ai_relevant": 1, "price": 120, "currency": "CHF"},
        {"ai_relevant": 1, "price": 999, "currency": "CHF", "_dup": True},
        {"ai_relevant": 1, "price": 888, "currency": "CHF", "single_price": 500, "single_estimated": 1},
        {"ai_relevant": 1, "price": 10, "currency": "CHF", "ai_condition": "defekt"},
    ]
    assert scoring.market_price(hits, FX, now=NOW) == 110


def test_goldset_market_price_below_min_prices_is_none():
    hits = [{"ai_relevant": 1, "price": 100, "currency": "CHF"}, {"ai_relevant": 1, "price": 110, "currency": "CHF"}]
    assert scoring.market_price(hits, FX, now=NOW) is None


# ---------- 4. ai_fair_chf-Leitplanken (10 Fälle) ----------

@pytest.mark.parametrize(
    "hit,market,new_price,expected_cap_check",
    [
        # Standard-Variante: 5x new_price wird auf new_price * 0.8 gedeckelt
        ({"title": "Gerät Standard", "ai_fair_chf": 5000.0, "ai_condition": "gut"}, 800.0, 1000.0, 800.0),
        # Standard-Variante ohne new_price: 5x market wird auf 1.45 * market gedeckelt
        ({"title": "Gerät Standard", "ai_fair_chf": 5000.0, "ai_condition": "gut"}, 1000.0, None, 1450.0),
        # Upgrade-Variante mit new_price: max 1.50 * new_price * 0.8 = 1200
        ({"title": "Laptop M4 Max 64GB 2TB", "ai_fair_chf": 5000.0, "ai_condition": "gut"}, 1000.0, 1000.0, 1200.0),
        # Upgrade-Variante ohne new_price: max 2.00 * market
        ({"title": "Laptop Ultra 128GB Komplett Set", "ai_fair_chf": 5000.0, "ai_condition": "gut"}, 1000.0, None, 2000.0),
        # Set-Items markieren als Upgrade
        ({"title": "Kamera", "ai_set_items": "inkl. Objektiv & Tasche", "ai_fair_chf": 2500.0, "ai_condition": "gut"}, 1000.0, 1000.0, 1200.0),
        # Nacktes 'Pro' oder 'SLS' ist KEIN Upgrade-Trigger
        ({"title": "Sensor Pro 4", "ai_fair_chf": 2000.0, "ai_condition": "gut"}, 400.0, 500.0, 400.0),
        ({"title": "Kite Rebel SLS 8m", "ai_fair_chf": 2000.0, "ai_condition": "gut"}, 600.0, 900.0, 720.0),
        # Low-End-Variante unterhalb Marktpreis bleibt unangetastet
        ({"title": "Mini Board Pico", "ai_fair_chf": 10.0, "ai_condition": "gut"}, 100.0, 40.0, 10.0),
        # Negativer oder ungültiger ai_fair_chf -> None
        ({"title": "Gerät", "ai_fair_chf": 0.0, "ai_condition": "gut"}, 100.0, 200.0, None),
        ({"title": "Gerät", "ai_fair_chf": "invalid", "ai_condition": "gut"}, 100.0, 200.0, None),
    ],
)
def test_goldset_ai_fair_guardrails(hit, market, new_price, expected_cap_check):
    got = scoring.clamped_ai_fair(hit, market=market, new_price=new_price)
    if expected_cap_check is None:
        assert got is None
    else:
        assert got == pytest.approx(expected_cap_check, rel=1e-6)


def test_goldset_standard_price_above_new_caps_score_despite_high_ai_fair():
    hit = {"platform": "tutti", "ai_shipping": "nein", "price": 1100.0, "currency": "CHF",
           "ai_condition": "gut", "ai_fair_chf": 5000.0}
    score, reason, _ = scoring.score_hit(hit, market=900.0, fx=FX, delivery=HOME, new_price=1000.0)
    assert score <= 30
    assert "teurer als neu" in reason


def test_goldset_upgrade_price_above_variant_cap_caps_score():
    hit = {"platform": "tutti", "ai_shipping": "nein", "title": "Laptop M4 Max 64GB",
           "price": 1600.0, "currency": "CHF", "ai_condition": "gut", "ai_fair_chf": 5000.0}
    score, reason, _ = scoring.score_hit(hit, market=1000.0, fx=FX, delivery=HOME, new_price=1000.0)
    assert score <= 30
    assert "Varianten-Neupreisgrenze" in reason


# ---------- 5. Matching-/Modellnummern-Grenzfälle (10 Fälle) ----------

@pytest.mark.parametrize(
    "query,title,expected",
    [
        ("MacBook Pro 16 M1", 'Apple MacBook Pro 14" M1 Pro 16GB RAM', False),
        ("MacBook Pro 16 M1", 'Apple MacBook Pro 16" M1 Pro 16GB/512GB', True),
        ("MacBook Pro 16 M1", "Apple MacBook Pro 16 inch 2021 16 GB RAM", True),
        ("Core Sensor Pro 4", "Core Sensor Pro 3 Bar", False),
        ("Core Sensor Pro 4", "Core Sensor Pro 4 Bar 2024", True),
        ("Kite 9m", "North Kite 12m kaum gebraucht", False),
        ("Kite 9m", "North Orbit 9m Kite", True),
        ("Poäng Schaukelstuhl", "IKEA Poang Schaukelstuhl Birke", True),
        ("MacBook Air 15 16GB", "MacBook Air 15 Zoll 8GB RAM 512GB SSD", False),
        ("MacBook Air 15 16GB", "MacBook Air 15 Zoll 16/512 GB", True),
    ],
)
def test_goldset_matching_edges(query, title, expected):
    assert matching.matches_query(query, title) is expected


def test_goldset_excluded_word_start_only():
    assert matching.excluded(["dell"], "Modell 2024") is False
    assert matching.excluded(["dell"], "Dell XPS 15") is True


# ---------- 6. Feedback-Negativ-Vorfilter & Few-Shot (6 Fälle) ----------

def test_goldset_feedback_exact_match_and_repeated_token_filter():
    search = {"query": "macbook pro 16", "alt_queries": []}
    favs = [{"title": "MacBook Pro 16 M1 Silber Top"}]
    fb = [
        {"title": "MacBook Pro 16 Hülle Filz grau"},
        {"title": "MacBook Pro 16 Hülle Leder schwarz"},
        {"title": "MacBook Pro 16 Tasche einmalig"},
        {"title": "MacBook Pro 16 Silber Einzelstück"},
    ]
    # Wiederholtes Token 'hulle' (gefoldet) blockiert; geschütztes 'silber' (Favorit) & 'macbook'/'pro' nicht
    neg_tokens = matching.feedback_negative_tokens(search, fb, favs, min_hits=2)
    assert "hulle" in neg_tokens
    assert "silber" not in neg_tokens
    assert "macbook" not in neg_tokens
    assert "pro" not in neg_tokens
    assert matching.matches_negative_feedback(search, "MacBook Pro 16 Hülle Leder schwarz", fb, favs) == "Ähnlich zu ausgeblendetem Inserat"
    assert matching.matches_negative_feedback(search, "Schicke Hülle MacBook Pro 16", fb, favs) == "Ausgeblendetes Muster (hulle)"
    assert matching.matches_negative_feedback(search, "MacBook Pro 16 Tasche blau", fb, favs) is None


def test_goldset_evaluate_listings_uses_feedback_before_gemini(monkeypatch):
    sid = db.save_search({"query": "tisch"})
    cfg = get_config()
    cfg["ai"]["gemini_api_key"] = "test-key"
    for ext, title in (("f1", "Tisch Glasdeckel rund"), ("f2", "Tisch Glasdeckel eckig")):
        l = Listing(platform="tutti", external_id=ext, title=title, url=f"https://x/{ext}", price=50)
        db.upsert_listing(l, "ok", [])
        db.add_hit(sid, l.key, False)
        db.hide_hit(sid, l.key)
        db.add_manual_feedback(sid, l.key)
    cand = Listing(platform="tutti", external_id="c1", title="Tisch Glasdeckel neu", url="https://x/c1", price=60)
    db.upsert_listing(cand, "ok", [])
    db.add_hit(sid, cand.key, False)

    calls = []
    monkeypatch.setattr(ai, "_gemini_json", lambda *a, **k: calls.append(1) or [])
    done = ai.evaluate_listings(sid)
    assert done == 1
    assert calls == []
    h = next(x for x in db.hits_for_search(sid) if x["key"] == cand.key)
    assert h["ai_relevant"] == 0 and "glasdeckel" in (h["ai_reason"] or "").lower()


def test_goldset_facts_prompt_deduplicates_few_shot():
    sid = db.save_search({"query": "sessel"})
    for i, t in enumerate(("Eames Lounge Holz", "Eames Lounge Holz!", "Vitra Plastik")):
        l = Listing(platform="tutti", external_id=f"p{i}", title=t, url=f"https://x/p{i}", price=200)
        db.upsert_listing(l, "ok", [])
        db.add_hit(sid, l.key, False)
        db.add_manual_feedback(sid, l.key)
    prompt = ai._facts_prompt(db.get_search(sid), [])
    assert prompt.count("Eames Lounge Holz") == 1
    assert "[relevant=false]" in prompt


# ---------- 7. Plattform-Drosselung (6 Fälle) ----------

def test_goldset_source_throttle_lifecycle():
    sid = db.save_search({"query": "seltenes produkt"})
    for i in range(4):
        db.record_source_yield(sid, "anibis", 0)
        st = db.source_throttle_states(sid)["anibis"]
        assert st["empty_streak"] == i + 1 and st["next_scan_after"] is None

    db.record_source_yield(sid, "anibis", 0)
    st5 = db.source_throttle_states(sid)["anibis"]
    assert st5["empty_streak"] == 5 and st5["next_scan_after"] is not None

    # Treffer setzt Streak & Pause zurück
    db.record_source_yield(sid, "anibis", 2)
    st_ok = db.source_throttle_states(sid)["anibis"]
    assert st_ok["empty_streak"] == 0 and st_ok["next_scan_after"] is None

    #Query-Änderung resettet Drosselung ebenfalls
    for _ in range(5):
        db.record_source_yield(sid, "anibis", 0)
    assert db.source_throttle_states(sid)["anibis"]["next_scan_after"] is not None
    db.save_search({**db.get_search(sid), "query": "anderes produkt"}, sid)
    assert db.source_throttle_states(sid)["anibis"]["empty_streak"] == 0
    assert db.source_throttle_states(sid)["anibis"]["next_scan_after"] is None


def test_goldset_runner_skips_throttled_but_bypasses_on_manual_single(monkeypatch):
    calls = []

    class EmptyAdapter(Adapter):
        name = "tutti"
        label = "Tutti"

        def search(self, query, source, min_price, max_price):
            calls.append(source)
            return []

    monkeypatch.setattr(runner, "all_adapters", lambda cfg: [EmptyAdapter(cfg)])
    sid = db.save_search({"query": "objekt"})
    for _ in range(5):
        db.record_source_yield(sid, "tutti", 0)
    runner.run("zeitplan")
    assert calls == []
    runner.run("manuell", search_ids=[sid])
    assert calls == ["tutti"]


def test_goldset_runner_error_does_not_increment_empty_streak(monkeypatch):
    class ErrAdapter(Adapter):
        name = "anibis"
        label = "Anibis"

        def search(self, query, source, min_price, max_price):
            raise BlockedError("403")

    monkeypatch.setattr(runner, "all_adapters", lambda cfg: [ErrAdapter(cfg)])
    sid = db.save_search({"query": "objekt"})
    runner.run("zeitplan")
    assert "anibis" not in db.source_throttle_states(sid)


# ---------- 8. Top-3-Delta-Push (8 Fälle) ----------

@pytest.mark.parametrize(
    "pay,new_total,expected",
    [
        (800, 1000, True),     # 20 % unter neu
        (900, 1000, True),     # genau 10 % unter neu
        (920, 1000, False),    # nur 8 % unter neu
        (1000, 1000, False),   # gleich teuer wie neu
        (1100, 1000, False),   # teurer als neu
        (500, None, True),     # kein Neupreis bekannt
    ],
)
def test_goldset_new_price_advantage(pay, new_total, expected):
    assert notify.has_new_price_advantage(pay, new_total) is expected


@pytest.mark.parametrize(
    "prev_pay,cur_pay,expected",
    [
        (500, 460, True),     # -40 CHF (-8 %)
        (500, 495, False),    # -5 CHF (-1 %)
        (80, 70, True),       # kleiner Preis: -10 CHF (-12.5 %)
        (80, 77, False),      # kleiner Preis: -3 CHF (-3.75 %)
        (500, 500, False),    # gleich
    ],
)
def test_goldset_significant_price_drop(prev_pay, cur_pay, expected):
    assert notify.is_significant_price_drop(prev_pay, cur_pay) is expected


def test_goldset_top3_delta_push_blocks_no_advantage_and_rank4(monkeypatch):
    monkeypatch.setattr(notify, "_publish", lambda *a, **k: False)
    db.kv_set("app_seen", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    sid = db.save_search({"query": "monitor"})
    db.set_new_price(sid, 400.0, "test", True)

    # Rang 1-3 nach Endpreis sind 320 (20 %), 330 (17.5 %) und 340 (15 %); 350 ist Rang 4, 380 ist Rang 5 (5 %)
    for idx, price in enumerate((380, 320, 330, 340, 350), 1):
        l = Listing(platform="tutti", external_id=f"m{idx}", title=f"Monitor {idx}", url=f"https://x/m{idx}", price=price)
        db.upsert_listing(l, "ok", [])
        db.add_hit(sid, l.key, True)
        db.update_hit_ai(sid, l.key, True, "ok", "gut", "nein")
        db.set_scores(sid, 360.0, [(80 - idx, "A", "", float(price), "", l.key)])

    sent = notify.notify_top_hits(sid)
    assert set(sent) == {"tutti:m2", "tutti:m3", "tutti:m4"}
    assert "tutti:m1" not in sent and "tutti:m5" not in sent
    assert notify.notify_top_hits(sid) == []

    # Auch wenn nur Angebote mit < 10 % Neupreisvorteil existieren -> kein Push
    sid2 = db.save_search({"query": "monitor neu"})
    db.set_new_price(sid2, 400.0, "test", True)
    l_close = Listing(platform="tutti", external_id="mc1", title="Monitor fast neu", url="https://x/mc1", price=380)
    db.upsert_listing(l_close, "ok", [])
    db.add_hit(sid2, l_close.key, True)
    db.update_hit_ai(sid2, l_close.key, True, "ok", "gut", "nein")
    db.set_scores(sid2, 450.0, [(75, "A", "", 380.0, "", l_close.key)])
    assert notify.notify_top_hits(sid2) == []


def test_goldset_top3_delta_push_notifies_price_drop_only_when_significant(monkeypatch):
    monkeypatch.setattr(notify, "_publish", lambda *a, **k: False)
    db.kv_set("app_seen", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    sid = db.save_search({"query": "kamera"})
    db.set_new_price(sid, 1000.0, "test", True)
    l = Listing(platform="tutti", external_id="k1", title="Kamera Top", url="https://x/k1", price=600)
    db.upsert_listing(l, "ok", [])
    db.add_hit(sid, l.key, True)
    db.update_hit_ai(sid, l.key, True, "ok", "gut", "nein")
    db.set_scores(sid, 800.0, [(85, "S", "", 600.0, "", l.key)])

    assert notify.notify_top_hits(sid) == ["tutti:k1"]
    assert notify.notify_top_hits(sid) == []

    # Mini-Preis-Drop (600 -> 595): kein Push
    db.update_listing_price("tutti:k1", 595.0, "CHF")
    db.set_scores(sid, 800.0, [(85, "S", "", 595.0, "", "tutti:k1")])
    assert notify.notify_top_hits(sid) == []

    # Spürbarer Preis-Drop (600 -> 520): Push mit Preis-Drop-Hinweis!
    db.update_listing_price("tutti:k1", 520.0, "CHF")
    db.set_scores(sid, 800.0, [(90, "S", "", 520.0, "", "tutti:k1")])
    sent = notify.notify_top_hits(sid)
    assert sent == ["tutti:k1"]
    notices = db.app_notices_after(0)
    assert any("Preis-Drop 600 CHF → 520 CHF" in n["body"] for n in notices)
    # Danach kein Doppel-Push für denselben Preis
    assert notify.notify_top_hits(sid) == []
