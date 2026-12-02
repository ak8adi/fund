"""Lernender KI-Berater (gemini-pro-latest): tägliche Recherche, Gruppen-/Produktanalyse, Check-Fragen & Chat-Gedächtnis."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone

from . import ai, db, views
from .config import get_config

log = logging.getLogger(__name__)
BRIEFING_MAX_AGE = timedelta(hours=20)
_inflight: set[str] = set()
_lock = threading.Lock()


def scope_key_for_search(search: dict | None) -> str:
    if not search:
        return ""
    grp = (search.get("group_name") or "").strip().lower()
    return f"g:{grp}" if grp else f"s:{search['id']}"


def searches_for_scope(scope_key: str) -> tuple[str, list[dict]]:
    all_searches = db.list_searches()
    if scope_key.startswith("g:"):
        gk = scope_key[2:].strip().lower()
        items = [s for s in all_searches if (s.get("group_name") or "").strip().lower() == gk]
        gs = db.get_group_settings(gk)
        label = (gs.get("group_name") if gs else None) or (items[0]["group_name"] if items else gk)
        return label, items
    if scope_key.startswith("s:") and scope_key[2:].isdigit():
        sid = int(scope_key[2:])
        s = db.get_search(sid)
        return (s["query"], [s]) if s else ("", [])
    return "", []


def build_context(scope_key: str) -> str:
    label, searches = searches_for_scope(scope_key)
    if not searches:
        return ""
    mem = db.get_advisor_memory(scope_key)
    lines = [f"Kaufprojekt: {label} ({'Gruppe mit ' + str(len(searches)) + ' Suchen' if len(searches) > 1 else 'Einzelsuche'})"]
    if scope_key.startswith("g:"):
        gs = db.get_group_settings(scope_key[2:])
        if gs and gs.get("requirements"):
            lines.append(f"Gruppen-KI-Filterung: {gs['requirements']}")
    if mem.get("preferences"):
        lines.append(f"Bisher gelernte Nutzer-Präferenzen: {mem['preferences']}")
    if mem.get("summary"):
        lines.append(f"Bisherige Erkenntnisse: {mem['summary']}")

    per_search = 6 if len(searches) == 1 else max(3, 12 // len(searches))
    for s in searches:
        v = views.build(s["id"])
        head = v["head"]
        lines.append(f"\n=== Suche: {s['query']} ===")
        if (s.get("requirements") or "").strip():
            lines.append(f"Such-KI-Filterung: {s['requirements'].strip()}")
        if head.get("new"):
            lines.append(f"Neupreis ab {head['new']['total']} CHF ({head['new']['shop']})")
        elif head.get("successor"):
            lines.append(f"Nicht mehr neu; Nachfolger ab {head['successor']['total']} CHF")
        if v["search"].get("market"):
            lines.append(f"Gebraucht-Marktpreis (Median): {round(v['search']['market'])} CHF")
        if v.get("missed"):
            lines.append(f"Bereits verkauft: {v['missed']['count']} (Median {v['missed']['median']} CHF)")

        favs = db.favorites_for_search(s["id"], limit=6)
        if favs:
            lines.append("♥ Favoriten des Nutzers: " + "; ".join(f"{f['title']} ({f.get('price') or '?'} {f.get('currency') or 'CHF'})" for f in favs))
        fb = db.manual_feedback_for_search(s["id"], limit=6)
        if fb:
            lines.append("× Vom Nutzer ausgeblendet: " + "; ".join(f"{x['title']} ({x.get('price') or '?'} {x.get('currency') or 'CHF'})" for x in fb))

        pool = [o for o in v["offers"] if not o["ko"]]
        pool.sort(key=lambda o: (not o.get("favorite"), not o["front"], -(o["ratio"] or 0)))
        for o in pool[:per_search]:
            tags = [x for x in (
                "♥" if o.get("favorite") else "",
                "★Top" if o["front"] else "",
                o["cond"] if o["cond"] != "unbekannt" else "",
                str(o["year"] or ""),
                o.get("img_note") or "",
                f"Bundle: {o['set_items']}" if o.get("set_items") else "",
                o.get("req_note") or "",
                o["platform"],
                o.get("location") or "",
            ) if x]
            price = f"Gebot {o['bid_chf']} CHF" if o.get("bidding") else f"{o['pay']} CHF"
            lines.append(f"- {o['title']} | {price} | {' · '.join(tags)}")
    return "\n".join(lines)


BRIEFING_SYSTEM = """Du bist der persönliche, mitdenkende Gebrauchtwaren-Berater in der App «Fund».
Analysiere das Kaufprojekt (Produkte, typische Jahrgänge, bekannte Stärken/Schwächen, Preis-Wert-Sweet-Spot, Bundles, aktuelle Top-Kandidaten) und prüfe ehrlich, ob man jetzt zuschlagen oder noch warten sollte.
Stelle ausserdem 1 bis 3 gezielte, kluge Check-Fragen an den Nutzer, deren Antworten künftige Suchen und die KI-Filterung schärfer machen (z.B. zu Jahrgängen, Material, Budget-Schmerzgrenze, Bundle-Wünschen oder konkreten Deals).
Antworte AUSSCHLIESSLICH als gültiges JSON:
{
  "briefing": "Kurze, fundierte Analyse auf Deutsch (max. 160 Wörter, klare Absätze oder Punkte, konkret auf Produkte/Preise/Jahrgänge eingehend)",
  "questions": [
    {"q": "Kurze präzise Frage?", "options": ["Antwort-Option 1", "Antwort-Option 2", "Antwort-Option 3"]}
  ],
  "preferences": "Kompakte Zusammenfassung der bisher gesicherten Nutzer-Präferenzen (max. 250 Zeichen, leer falls noch unklar)",
  "summary": "Lern-Gedächtnis über den aktuellen Markt & Stand (max. 250 Zeichen)"
}"""

CHAT_SYSTEM = """Du bist der persönliche, lernende Gebrauchtwaren-Berater in der App «Fund».
Beantworte die Nachricht des Nutzers konkret anhand der vorliegenden Angebote, Jahrgänge, Vor- & Nachteile und bisherigen Erkenntnisse.
Wenn der Nutzer eine Präferenz äussert oder eine Check-Frage beantwortet, übernimm sie SOFORT dauerhaft ins Lern-Gedächtnis («preferences» & «summary»), damit künftige Scans danach filtern.
Antworte AUSSCHLIESSLICH als gültiges JSON:
{
  "reply": "Direkte, kluge und knappe Antwort auf Deutsch (mit konkreten Angeboten/Jahrgängen/Vor- & Nachteilen)",
  "questions": [
    {"q": "Optionale gezielte Rückfrage?", "options": ["Option A", "Option B"]}
  ],
  "preferences": "Aktualisierte, kompakte Nutzer-Präferenzen für künftige Scans (max. 300 Zeichen)",
  "summary": "Aktualisiertes Lern-Gedächtnis (max. 300 Zeichen)"
}"""


def _clean_questions(raw) -> list[dict]:
    out: list[dict] = []
    for item in (raw if isinstance(raw, list) else [])[:3]:
        if not isinstance(item, dict) or not item.get("q"):
            continue
        opts = [str(o).strip()[:60] for o in (item.get("options") or []) if str(o).strip()][:4]
        out.append({"q": str(item["q"]).strip()[:140], "options": opts})
    return out


def _fresh_enough(ts: str | None) -> bool:
    if not ts:
        return False
    try:
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - dt < BRIEFING_MAX_AGE
    except Exception:
        return False


def run_briefing(scope_key: str, force: bool = False) -> dict:
    mem = db.get_advisor_memory(scope_key)
    if not force and _fresh_enough(mem.get("last_briefing_at")) and mem.get("last_briefing"):
        return {"memory": mem, "messages": db.list_advisor_messages(scope_key)}

    api_key = (get_config().get("ai") or {}).get("gemini_api_key")
    ctx = build_context(scope_key)
    if not api_key or not ctx:
        return {"memory": mem, "messages": db.list_advisor_messages(scope_key)}

    data = ai._gemini_json(ctx, BRIEFING_SYSTEM, api_key, models=ai.MODELS_PRO, timeout=90)
    if not isinstance(data, dict):
        data = {}
    briefing = str(data.get("briefing") or "").strip()
    questions = _clean_questions(data.get("questions"))
    prefs = str(data.get("preferences") if data.get("preferences") is not None else mem.get("preferences") or "")[:300]
    summary = str(data.get("summary") if data.get("summary") is not None else mem.get("summary") or "")[:300]
    if briefing:
        db.save_advisor_memory(
            scope_key,
            summary=summary,
            preferences=prefs,
            last_briefing=briefing,
            last_questions=questions,
            touch_briefing=True,
        )
        db.add_advisor_message(scope_key, "assistant", briefing, questions)
    return {"memory": db.get_advisor_memory(scope_key), "messages": db.list_advisor_messages(scope_key)}


def chat(scope_key: str, user_message: str) -> dict:
    msg = (user_message or "").strip()[:1000]
    mem = db.get_advisor_memory(scope_key)
    if not msg:
        return {"memory": mem, "messages": db.list_advisor_messages(scope_key)}

    db.add_advisor_message(scope_key, "user", msg)
    api_key = (get_config().get("ai") or {}).get("gemini_api_key")
    ctx = build_context(scope_key)
    if not api_key or not ctx:
        return {"memory": mem, "messages": db.list_advisor_messages(scope_key)}

    history = db.list_advisor_messages(scope_key, limit=10)
    prompt = f"{ctx}\n\nBisheriger Berater-Chat:\n" + json.dumps(
        [{"role": m["role"], "content": m["content"]} for m in history], ensure_ascii=False
    )
    data = ai._gemini_json(prompt, CHAT_SYSTEM, api_key, models=ai.MODELS_PRO, timeout=90)
    if not isinstance(data, dict):
        data = {}
    reply = str(data.get("reply") or "").strip() or "Konnte keine Antwort erzeugen."
    questions = _clean_questions(data.get("questions"))
    prefs = str(data.get("preferences") if data.get("preferences") is not None else mem.get("preferences") or "")[:300]
    summary = str(data.get("summary") if data.get("summary") is not None else mem.get("summary") or "")[:300]
    db.save_advisor_memory(
        scope_key,
        summary=summary,
        preferences=prefs,
        last_questions=questions,
    )
    db.add_advisor_message(scope_key, "assistant", reply, questions)
    return {"memory": db.get_advisor_memory(scope_key), "messages": db.list_advisor_messages(scope_key)}


def maybe_run_daily_briefing_async(scope_key: str) -> None:
    """Startet das tägliche Berater-Briefing maximal 1× alle 20 Stunden im Hintergrund."""
    if not scope_key or not (get_config().get("ai") or {}).get("gemini_api_key"):
        return
    mem = db.get_advisor_memory(scope_key)
    if _fresh_enough(mem.get("last_briefing_at")) and mem.get("last_briefing"):
        return
    with _lock:
        if scope_key in _inflight:
            return
        _inflight.add(scope_key)

    def _work():
        try:
            run_briefing(scope_key, force=False)
        except Exception as exc:
            log.info("Berater-Briefing für %s übersprungen: %s", scope_key, exc)
        finally:
            with _lock:
                _inflight.discard(scope_key)

    threading.Thread(target=_work, daemon=True).start()
