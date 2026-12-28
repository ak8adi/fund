"""Tests für Kaltstart-/Cache-Optimierungen und serielle Gemini-Hintergrund-Warteschlange."""

import httpx

from fundus import ai, db, scoring, views
from fundus.models import Listing


def test_set_scores_skips_unchanged_rows_and_preserves_view_cache():
    sid = db.save_search({"query": "macbook pro"})
    for i, p in enumerate((900, 1000, 1100, 1200)):
        l = Listing(platform="tutti", external_id=f"m{i}", title=f"MacBook Pro {i}", url=f"https://x/{i}", price=p)
        db.upsert_listing(l, "ok", [])
        db.add_hit(sid, l.key, False)
        db.update_hit_ai(sid, l.key, True, "passt", "gut", "ja")

    scoring.rescore_search(sid)
    stamp_before = db.build_stamp(sid)
    cached_view = views.build(sid)

    # Zweites Rescore ohne Datenänderung darf keine Trigger feuern und den View-Cache nicht verwerfen
    scoring.rescore_search(sid)
    assert db.build_stamp(sid) == stamp_before
    assert views.build(sid) is cached_view


def test_gemini_all_cooldown_probes_only_earliest_expiring_model(monkeypatch):
    ai._model_cooldown.clear()
    now_m = ai.time.monotonic()
    ai._model_cooldown["m-late"] = now_m + 300.0
    ai._model_cooldown["m-soon"] = now_m + 30.0
    ai._model_cooldown["m-mid"] = now_m + 120.0

    called = []

    def fake_post(url, json=None, headers=None, timeout=60):
        model = url.split("/models/")[1].split(":")[0]
        called.append(model)
        req = httpx.Request("POST", url)
        return httpx.Response(429, headers={"Retry-After": "420"}, request=req)

    monkeypatch.setattr(httpx, "post", fake_post)
    try:
        ai._gemini_json("p", "s", "k", models=("m-late", "m-soon", "m-mid"))
    except RuntimeError as exc:
        assert "429" in str(exc)
    assert called == ["m-soon"]
    assert ai._model_cooldown["m-soon"] >= now_m + 419.0
    ai._model_cooldown.clear()


def test_background_pipeline_does_not_abort_or_run_valuations_when_open_hits_remain(monkeypatch):
    sid = db.save_search({"query": "vitra stuhl"})
    l = Listing(platform="tutti", external_id="v1", title="Vitra Stuhl Holz", url="https://x/v1", price=180)
    db.upsert_listing(l, "ok", [])
    db.add_hit(sid, l.key, True)
    assert db.has_unevaluated_hits(sid)

    eval_calls = []
    val_calls = []
    notify_calls = []

    monkeypatch.setattr(ai, "BG_RETRY_DELAYS_SEC", (0.0, 0.0))
    monkeypatch.setattr(ai, "BG_STEP_DELAY_SEC", 0.0)
    monkeypatch.setattr(ai, "evaluate_listings", lambda s: eval_calls.append(s) or 0)
    monkeypatch.setattr(ai, "estimate_fair_values", lambda s: val_calls.append(s) or 0)
    monkeypatch.setattr(ai, "notify_top_hits", lambda s: notify_calls.append(s))

    ai._evaluate_search_pipeline(sid)
    # 1 Erstversuch + 2 Retries, danach sauber vertagt OHNE unfertige Valuations/Notifications auszulösen
    assert len(eval_calls) == 3
    assert val_calls == []
    assert notify_calls == []
