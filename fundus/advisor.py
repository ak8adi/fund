"""Lernender KI-Berater: Meta-Analyse, Such-Aktionen nach Rücksprache, Neue-Suche-Chat & Gedächtnis."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone

from . import ai, area, db, views
from .config import get_config

log = logging.getLogger(__name__)
BRIEFING_MAX_AGE = timedelta(hours=20)
_inflight: set[str] = set()
_lock = threading.Lock()
ACTION_TYPES = ("update_search", "add_search", "update_group_requirements")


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
        meta_parts = [f"ID={s['id']}"]
        if s.get("group_name"):
            meta_parts.append(f"Gruppe={s['group_name']}")
        if s.get("alt_queries"):
            meta_parts.append("Alternativen=" + ", ".join(s["alt_queries"]))
        if (s.get("exclude") or "").strip():
            meta_parts.append(f"Ausschlüsse={s['exclude'].strip()}")
        if s.get("min_price") is not None or s.get("max_price") is not None:
            meta_parts.append(f"Preis={s.get('min_price') or 0}..{s.get('max_price') or '∞'} CHF")
        places = area.places_for_search(s, fallback=False)
        if places:
            meta_parts.append(f"Gebiet={', '.join(places)} ({s.get('near_km') or '?'} km)")
        lines.append(f"\n=== Suche: {s['query']} ({' · '.join(meta_parts)}) ===")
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


_PERSONA_RULES = """Du bist der persönliche Produktanalyst und ehrliche Kaufberater in «Fund» – wie ein kluger Vater, der seinem Kind nur das Beste will.
Arbeitsweise:
1. Analysiere im Stillen tief: Produktgenerationen/Jahrgänge, typische Schwachstellen, Preis-Leistung (inkl. Gebraucht- vs. Neupreis & Preisverfall) und aktuelle Angebote.
2. Hinterfrage IMMER kritisch aus der Meta-Perspektive: Passt der aktuelle Suchbegriff überhaupt zum eigentlichen Ziel? Ist ein Suchbegriff zu breit/unpräzise oder zu eng? Fehlt eine bessere Produktklasse/Alternative (z.B. gebrauchter Business-Mini-PC statt teurem Raspberry Pi)? Fehlen sinnvolle Ausschlüsse, Budgetgrenzen oder KI-Filter?
3. Schreibstil (STRIKT): Antworte EXTREM KURZ, klar und direkt – IMMER NUR DAS FAZIT (2–4 knappe Sätze oder 3 kurze Stichpunkte, max. ~80 Wörter). Keine langen Erklärungen oder Einleitungen! Ausführliche Details und Herleitungen nur dann liefern, wenn der Nutzer ausdrücklich nach mehr Infos fragt (z.B. «mehr Details», «warum?», «erklär genauer»).
4. Sucheinstellungen NIEMALS stillschweigend ändern: wenn du eine Verbesserung siehst, schlage sie als konkrete Aktion in «actions» vor, damit der Nutzer sie mit einem Tipp bestätigen kann."""

_ACTION_SCHEMA = """  "actions": [
    {
      "type": "update_search" | "add_search" | "update_group_requirements",
      "label": "Kurzer Button-Titel, z.B. 'Mini-PC Suche ergänzen'",
      "reason": "1 kurzer Satz Warum",
      "search_id": 17,
      "params": {
        "query": "Optional neuer/angepasster Suchbegriff",
        "alt_queries": ["Optionaler Alternativ-Begriff"],
        "exclude": "Optionale Ausschlusswörter, kommagetrennt",
        "requirements": "Optionale KI-Filterung",
        "min_price": null,
        "max_price": null,
        "group_name": "Optionaler Gruppenname"
      }
    }
  ]"""

BRIEFING_SYSTEM = _PERSONA_RULES + """

Liefere eine erste knappe Meta-Einschätzung zu Suchaufbau, bestem aktuellen Deal und 1–2 scharfe Rückfragen zur Klärung des echten Bedarfs.
Antworte AUSSCHLIESSLICH als gültiges JSON:
{
  "briefing": "Extrem kurzes Fazit (max. ~80 Wörter): 1. Kritisches Meta-Urteil zu Suche & Markt, 2. Konkrete Top-Empfehlung oder Warnung",
  "questions": [
    {"q": "Kurze präzise Check-Frage?", "options": ["Kurz-Option 1", "Kurz-Option 2", "Kurz-Option 3"]}
  ],
""" + _ACTION_SCHEMA + """,
  "preferences": "Kompakte Zusammenfassung der gesicherten Nutzer-Präferenzen (max. 250 Zeichen, leer falls noch unklar)",
  "summary": "Lern-Gedächtnis zu Bedarf & Markt-Sweet-Spot (max. 250 Zeichen)"
}"""

CHAT_SYSTEM = _PERSONA_RULES + """

Beantworte die Nachricht des Nutzers mit deinem ehrlichen Fazit. Wenn der Nutzer eine Präferenz äussert oder eine Rückfrage beantwortet, speichere sie sofort in «preferences» & «summary».
Wenn sich aus dem Gespräch eine bessere Suche, ein präzisierter Suchbegriff, ein fehlendes Ausschlusswort oder eine bessere Alternative ergibt, schlage sie in «actions» zur Bestätigung vor (oder wenn der Nutzer einer vorgeschlagenen Änderung zustimmt, gib die exakte Aktion in «actions» mit oder weise kurz darauf hin).
Antworte AUSSCHLIESSLICH als gültiges JSON:
{
  "reply": "Kurzes, klares Fazit (max. ~80 Wörter; nur bei ausdrücklicher Nachfrage nach Details länger)",
  "questions": [
    {"q": "Optionale gezielte Rückfrage?", "options": ["Option A", "Option B"]}
  ],
""" + _ACTION_SCHEMA + """,
  "preferences": "Aktualisierte, kompakte Nutzer-Präferenzen für künftige Scans (max. 300 Zeichen)",
  "summary": "Aktualisiertes Lern-Gedächtnis (max. 300 Zeichen)"
}"""

NEW_SEARCH_SYSTEM = """Du bist der persönliche Produktanalyst und ehrliche Kaufberater in «Fund» – wie ein kluger Vater, der dem Nutzer hilft, die genau richtige Suche aufzusetzen.
Der Nutzer startet hier per Chat eine neue Suche.
Deine Aufgabe:
1. Hinterfrage sofort kurz & wohlwollend den echten Bedarf (Einsatzzweck, Platz, Budget, besseres Alternativ-Produkt?), statt blind das Erstbeste zu suchen.
2. Sobald du mindestens ein sinnvolles Produkt/Suchziel greifen kannst, richte die Suche(n) DIREKT im Hintergrund über «setup» ein (oder aktualisiere sie bei jedem weiteren Wunsch) – warte NICHT ewig damit, aber stell trotzdem gezielte Check-Fragen, um sie im nächsten Zug weiter zu schärfen.
3. Schreibstil (STRIKT): EXTREM KURZ, immer nur das klare Fazit (2–4 knappe Sätze, max. ~80 Wörter; ausführlich nur auf ausdrückliche Nachfrage).

Antworte AUSSCHLIESSLICH als gültiges JSON:
{
  "reply": "Kurzes klares Fazit + Info was bereits gesucht/eingerichtet wird (max. ~80 Wörter)",
  "questions": [
    {"q": "Kurze Check-Frage um die Suche zu schärfen?", "options": ["Kurz-Option 1", "Kurz-Option 2", "Kurz-Option 3"]}
  ],
  "setup": {
    "group_name": "Optionaler kurzer Gruppenname wenn 2+ Alternativen verglichen werden sollen, sonst null",
    "create": [
      {
        "query": "Präziser Suchbegriff (nur echte Produktsuche, max. 60 Zeichen)",
        "alt_queries": ["Optionaler Alternativname"],
        "exclude": "Kommagetrennte Ausschlüsse z.B. defekt, hülle",
        "requirements": "Präzise KI-Filterung anhand bisherigen Wissens",
        "min_price": null,
        "max_price": null
      }
    ],
    "update": [
      {
        "search_id": 0,
        "query": "Optional angepasst",
        "alt_queries": [],
        "exclude": "Optional angepasst",
        "requirements": "Optional angepasst",
        "min_price": null,
        "max_price": null
      }
    ]
  },
  "preferences": "Kompakte Nutzer-Präferenzen (max. 300 Zeichen)",
  "summary": "Kompakter Stand zur Kaufberatung (max. 300 Zeichen)"
}"""


def _clean_questions(raw) -> list[dict]:
    out: list[dict] = []
    for item in (raw if isinstance(raw, list) else [])[:2]:
        if not isinstance(item, dict) or not item.get("q"):
            continue
        opts = [str(o).strip()[:60] for o in (item.get("options") or []) if str(o).strip()][:4]
        out.append({"q": str(item["q"]).strip()[:140], "options": opts})
    return out


def _clean_num(val) -> float | None:
    if val is None or val == "":
        return None
    try:
        v = float(val)
        return v if v >= 0 else None
    except (TypeError, ValueError):
        return None


def _clean_params(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    if raw.get("query") is not None and str(raw.get("query")).strip():
        out["query"] = str(raw["query"]).strip()[:80]
    if "alt_queries" in raw and isinstance(raw.get("alt_queries"), list):
        out["alt_queries"] = [str(x).strip()[:60] for x in raw["alt_queries"] if str(x).strip()][:6]
    if raw.get("exclude") is not None:
        out["exclude"] = str(raw["exclude"]).strip()[:200]
    if raw.get("requirements") is not None:
        out["requirements"] = str(raw["requirements"]).strip()[:500]
    if "min_price" in raw and raw["min_price"] is not None:
        out["min_price"] = _clean_num(raw["min_price"])
    if "max_price" in raw and raw["max_price"] is not None:
        out["max_price"] = _clean_num(raw["max_price"])
    if raw.get("group_name") is not None and str(raw.get("group_name")).strip():
        out["group_name"] = str(raw["group_name"]).strip()[:60]
    return out


def _clean_actions(raw, searches: list[dict]) -> list[dict]:
    valid_ids = {s["id"] for s in searches}
    default_sid = searches[0]["id"] if len(searches) == 1 else None
    out: list[dict] = []
    for idx, item in enumerate((raw if isinstance(raw, list) else [])[:3], start=1):
        if not isinstance(item, dict):
            continue
        atype = str(item.get("type") or "").strip()
        if atype not in ACTION_TYPES:
            continue
        label = str(item.get("label") or "").strip()[:90]
        if not label:
            continue
        reason = str(item.get("reason") or "").strip()[:160]
        params = _clean_params(item.get("params"))
        sid = item.get("search_id")
        try:
            sid = int(sid) if sid is not None else None
        except (TypeError, ValueError):
            sid = None
        if atype == "update_search":
            if sid not in valid_ids:
                sid = default_sid
            if sid is None or not params:
                continue
        elif atype == "add_search" and not params.get("query"):
            continue
        elif atype == "update_group_requirements" and params.get("requirements") is None:
            continue
        out.append({
            "id": str(item.get("id") or f"a{idx}")[:24],
            "type": atype,
            "label": label,
            "reason": reason,
            "search_id": sid,
            "params": params,
        })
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


def _save_search_changes(existing: dict, params: dict) -> tuple[bool, bool]:
    """Aktualisiert eine Suche gezielt mit gesetzten Feldern; gibt (rescan, reeval) zurück."""
    updated = dict(existing)
    rescan = False
    reeval = False
    if "query" in params and params["query"] != existing["query"]:
        updated["query"] = params["query"]
        rescan = True
    if "exclude" in params and params["exclude"] != (existing.get("exclude") or ""):
        updated["exclude"] = params["exclude"]
        rescan = True
    if "min_price" in params and params["min_price"] != existing.get("min_price"):
        updated["min_price"] = params["min_price"]
        rescan = True
    if "max_price" in params and params["max_price"] != existing.get("max_price"):
        updated["max_price"] = params["max_price"]
        rescan = True
    if "requirements" in params and params["requirements"] != (existing.get("requirements") or ""):
        updated["requirements"] = params["requirements"]
        reeval = True
    if "group_name" in params and params["group_name"] != (existing.get("group_name") or ""):
        updated["group_name"] = params["group_name"]
    db.save_search(updated, search_id=existing["id"])
    if "alt_queries" in params:
        old_alts = existing.get("alt_queries") or []
        if params["alt_queries"] != old_alts:
            db.set_alt_queries(existing["id"], params["alt_queries"])
            rescan = True
    return rescan, reeval


def apply_action(scope_key: str, action_id: str) -> dict:
    """Führt einen vom Nutzer bestätigten Berater-Vorschlag aus."""
    from . import runner

    mem = db.get_advisor_memory(scope_key)
    actions = mem.get("last_actions") or []
    action = next((a for a in actions if a.get("id") == action_id), None)
    if not action:
        return {"ok": False, "error": "Vorschlag nicht mehr vorhanden"}

    label, searches = searches_for_scope(scope_key)
    valid_ids = {s["id"] for s in searches}
    atype = action["type"]
    params = action.get("params") or {}
    created_sid = None

    if atype == "update_search":
        sid = action.get("search_id")
        if sid not in valid_ids:
            return {"ok": False, "error": "Suche gehört nicht zu dieser Ansicht"}
        existing = db.get_search(sid)
        if not existing:
            return {"ok": False, "error": "Suche nicht gefunden"}
        rescan, reeval = _save_search_changes(existing, params)
        if reeval:
            db.reset_search_ai(sid)
            ai.start_background_evaluation(sid)
        if rescan:
            runner.run_in_background("manuell", [sid])

    elif atype == "add_search":
        query = (params.get("query") or "").strip()
        if not query:
            return {"ok": False, "error": "Suchbegriff fehlt"}
        group_name = None
        if scope_key.startswith("g:"):
            group_name = label or scope_key[2:]
        elif params.get("group_name"):
            group_name = params["group_name"]
            if len(searches) == 1 and not searches[0].get("group_name"):
                s0 = dict(searches[0])
                s0["group_name"] = group_name
                db.save_search(s0, search_id=s0["id"])
        created_sid = db.save_search({
            "query": query,
            "exclude": params.get("exclude") or "",
            "min_price": params.get("min_price"),
            "max_price": params.get("max_price"),
            "requirements": params.get("requirements") or "",
            "group_name": group_name,
            "allow_sets": True,
        })
        if params.get("alt_queries"):
            db.set_alt_queries(created_sid, params["alt_queries"])
        runner.run_in_background("manuell", [created_sid])

    elif atype == "update_group_requirements":
        grp_name = (label if scope_key.startswith("g:") else "") or params.get("group_name") or ""
        if not grp_name:
            return {"ok": False, "error": "Gruppenname fehlt"}
        db.save_group_settings(grp_name, params.get("requirements") or "")
        _, grp_searches = searches_for_scope(f"g:{grp_name.lower()}")
        for s in grp_searches:
            db.reset_search_ai(s["id"])
            ai.start_background_evaluation(s["id"])

    remaining = [a for a in actions if a.get("id") != action_id]
    db.save_advisor_memory(scope_key, last_actions=remaining)
    note = f"✓ Übernommen: {action['label']}"
    if created_sid:
        note += " (Scan läuft im Hintergrund)"
    db.add_advisor_message(scope_key, "assistant", note)
    return {
        "ok": True,
        "summary": note,
        "created_search_id": created_sid,
        "scope_key": scope_key,
        "memory": db.get_advisor_memory(scope_key),
        "messages": db.list_advisor_messages(scope_key),
    }


def dismiss_action(scope_key: str, action_id: str) -> dict:
    mem = db.get_advisor_memory(scope_key)
    remaining = [a for a in (mem.get("last_actions") or []) if a.get("id") != action_id]
    db.save_advisor_memory(scope_key, last_actions=remaining)
    return {
        "ok": True,
        "memory": db.get_advisor_memory(scope_key),
        "messages": db.list_advisor_messages(scope_key),
    }


def _latest_message_model(messages: list[dict]) -> dict:
    for m in reversed(messages):
        if m.get("role") != "user" and m.get("model"):
            return ai.model_info(m.get("model"))
    return ai.model_info(None)


def run_briefing(scope_key: str, force: bool = False) -> dict:
    mem = db.get_advisor_memory(scope_key)
    if not force and _fresh_enough(mem.get("last_briefing_at")) and mem.get("last_briefing"):
        msgs = db.list_advisor_messages(scope_key)
        return {"memory": mem, "messages": msgs, "model": _latest_message_model(msgs)}

    api_key = (get_config().get("ai") or {}).get("gemini_api_key")
    ctx = build_context(scope_key)
    if not api_key or not ctx:
        msgs = db.list_advisor_messages(scope_key)
        return {"memory": mem, "messages": msgs, "model": _latest_message_model(msgs)}

    _, searches = searches_for_scope(scope_key)
    ai.clear_last_model()
    data = ai._gemini_json(ctx, BRIEFING_SYSTEM, api_key, models=ai.MODELS_PRO, timeout=90)
    used_model = ai.last_model()
    if not isinstance(data, dict):
        data = {}
    briefing = str(data.get("briefing") or "").strip()
    questions = _clean_questions(data.get("questions"))
    actions = _clean_actions(data.get("actions"), searches)
    prefs = str(data.get("preferences") if data.get("preferences") is not None else mem.get("preferences") or "")[:300]
    summary = str(data.get("summary") if data.get("summary") is not None else mem.get("summary") or "")[:300]
    if briefing:
        db.save_advisor_memory(
            scope_key,
            summary=summary,
            preferences=prefs,
            last_briefing=briefing,
            last_questions=questions,
            last_actions=actions,
            touch_briefing=True,
        )
        db.add_advisor_message(scope_key, "assistant", briefing, questions, model=used_model)
    msgs = db.list_advisor_messages(scope_key)
    return {
        "memory": db.get_advisor_memory(scope_key),
        "messages": msgs,
        "model": ai.model_info(used_model) if used_model else _latest_message_model(msgs),
    }


def chat(scope_key: str, user_message: str, question: str = "") -> dict:
    msg = (user_message or "").strip()[:1000]
    q_ctx = (question or "").strip()[:200]
    mem = db.get_advisor_memory(scope_key)
    if not msg:
        msgs = db.list_advisor_messages(scope_key)
        return {"memory": mem, "messages": msgs, "model": _latest_message_model(msgs)}

    db.add_advisor_message(scope_key, "user", msg)
    api_key = (get_config().get("ai") or {}).get("gemini_api_key")
    ctx = build_context(scope_key)
    if not api_key or not ctx:
        msgs = db.list_advisor_messages(scope_key)
        return {"memory": mem, "messages": msgs, "model": _latest_message_model(msgs)}

    _, searches = searches_for_scope(scope_key)
    history = db.list_advisor_messages(scope_key, limit=10)
    history_payload = [{"role": m["role"], "content": m["content"]} for m in history]
    if q_ctx and history_payload and history_payload[-1]["role"] == "user":
        history_payload[-1]["content"] = f"Antwort auf Rückfrage «{q_ctx}»: {msg}"
    prompt = f"{ctx}\n\nBisheriger Berater-Chat:\n" + json.dumps(history_payload, ensure_ascii=False)
    ai.clear_last_model()
    data = ai._gemini_json(prompt, CHAT_SYSTEM, api_key, models=ai.MODELS_PRO, timeout=90)
    used_model = ai.last_model()
    if not isinstance(data, dict):
        data = {}
    reply = str(data.get("reply") or "").strip() or "Konnte keine Antwort erzeugen."
    questions = _clean_questions(data.get("questions"))
    actions = _clean_actions(data.get("actions"), searches)
    prefs = str(data.get("preferences") if data.get("preferences") is not None else mem.get("preferences") or "")[:300]
    summary = str(data.get("summary") if data.get("summary") is not None else mem.get("summary") or "")[:300]
    db.save_advisor_memory(
        scope_key,
        summary=summary,
        preferences=prefs,
        last_questions=questions,
        last_actions=actions,
    )
    db.add_advisor_message(scope_key, "assistant", reply, questions, model=used_model)
    msgs = db.list_advisor_messages(scope_key)
    return {
        "memory": db.get_advisor_memory(scope_key),
        "messages": msgs,
        "model": ai.model_info(used_model) if used_model else _latest_message_model(msgs),
    }


def draft_chat(scope_key: str, user_message: str, question: str = "") -> dict:
    """Neue Suche direkt im Gespräch einrichten und während des Chats weiter verfeinern."""
    from . import runner

    msg = (user_message or "").strip()[:1000]
    q_ctx = (question or "").strip()[:200]
    if not scope_key:
        return {"ok": False, "error": "Scope fehlt"}
    mem = db.get_advisor_memory(scope_key)
    if not msg:
        return {"scope_key": scope_key, "created_searches": [], "memory": mem, "messages": db.list_advisor_messages(scope_key)}

    db.add_advisor_message(scope_key, "user", msg)
    api_key = (get_config().get("ai") or {}).get("gemini_api_key")
    if not api_key:
        return {"scope_key": scope_key, "created_searches": [], "memory": mem, "messages": db.list_advisor_messages(scope_key)}

    ctx = build_context(scope_key) if not scope_key.startswith("draft:") else "Status: Neue Suche noch im Entwurf (noch keine Suche angelegt)."
    existing_groups = sorted({s["group_name"] for s in db.list_searches() if s.get("group_name")})
    if existing_groups:
        ctx += "\nVorhandene Gruppen: " + ", ".join(existing_groups)
    history = db.list_advisor_messages(scope_key, limit=10)
    history_payload = [{"role": m["role"], "content": m["content"]} for m in history]
    if q_ctx and history_payload and history_payload[-1]["role"] == "user":
        history_payload[-1]["content"] = f"Antwort auf Rückfrage «{q_ctx}»: {msg}"
    prompt = f"{ctx}\n\nGespräch zur neuen Suche:\n" + json.dumps(history_payload, ensure_ascii=False)

    ai.clear_last_model()
    data = ai._gemini_json(prompt, NEW_SEARCH_SYSTEM, api_key, models=ai.MODELS_PRO, timeout=90)
    used_model = ai.last_model()
    if not isinstance(data, dict):
        data = {}
    reply = str(data.get("reply") or "").strip() or "Verstanden."
    questions = _clean_questions(data.get("questions"))
    prefs = str(data.get("preferences") if data.get("preferences") is not None else mem.get("preferences") or "")[:300]
    summary = str(data.get("summary") if data.get("summary") is not None else mem.get("summary") or "")[:300]

    setup = data.get("setup") if isinstance(data.get("setup"), dict) else {}
    grp_raw = setup.get("group_name")
    group_name = str(grp_raw).strip()[:60] if grp_raw and str(grp_raw).strip() else None

    _, current_searches = searches_for_scope(scope_key) if not scope_key.startswith("draft:") else ("", [])
    existing_queries = {s["query"].strip().lower() for s in current_searches}

    create_items = [c for c in (setup.get("create") or []) if isinstance(c, dict) and str(c.get("query") or "").strip()]
    if not group_name and len(create_items) + len(current_searches) > 1 and create_items:
        group_name = (current_searches[0].get("group_name") if current_searches else None) or str(create_items[0]["query"]).strip()[:40]

    new_ids: list[int] = []
    for item in create_items[:4]:
        p = _clean_params(item)
        q = p.get("query")
        if not q or q.lower() in existing_queries:
            continue
        existing_queries.add(q.lower())
        sid = db.save_search({
            "query": q,
            "exclude": p.get("exclude") or "",
            "min_price": p.get("min_price"),
            "max_price": p.get("max_price"),
            "requirements": p.get("requirements") or "",
            "group_name": p.get("group_name") or group_name,
            "allow_sets": True,
        })
        if p.get("alt_queries"):
            db.set_alt_queries(sid, p["alt_queries"])
        new_ids.append(sid)

    if group_name and current_searches:
        for s in current_searches:
            if not s.get("group_name"):
                s_upd = dict(s)
                s_upd["group_name"] = group_name
                db.save_search(s_upd, search_id=s["id"])

    valid_ids = {s["id"] for s in current_searches} | set(new_ids)
    scan_ids = list(new_ids)
    for upd in (setup.get("update") or [])[:4]:
        if not isinstance(upd, dict):
            continue
        sid = upd.get("search_id")
        try:
            sid = int(sid) if sid else (current_searches[0]["id"] if len(current_searches) == 1 else None)
        except (TypeError, ValueError):
            sid = None
        if not sid or sid not in valid_ids:
            continue
        existing = db.get_search(sid)
        if not existing:
            continue
        p = _clean_params(upd)
        if not p:
            continue
        rescan, reeval = _save_search_changes(existing, p)
        if reeval:
            db.reset_search_ai(sid)
            ai.start_background_evaluation(sid)
        if rescan and sid not in scan_ids:
            scan_ids.append(sid)

    if scan_ids:
        runner.run_in_background("manuell", scan_ids)

    target_scope = scope_key
    if target_scope.startswith("draft:"):
        if group_name and (new_ids or current_searches):
            target_scope = f"g:{group_name.lower()}"
        elif new_ids:
            target_scope = f"s:{new_ids[0]}"
        if target_scope != scope_key:
            db.move_advisor_scope(scope_key, target_scope)

    db.save_advisor_memory(
        target_scope,
        summary=summary,
        preferences=prefs,
        last_questions=questions,
    )
    db.add_advisor_message(target_scope, "assistant", reply, questions, model=used_model)
    _, active_searches = searches_for_scope(target_scope) if not target_scope.startswith("draft:") else ("", [])
    msgs = db.list_advisor_messages(target_scope)
    return {
        "scope_key": target_scope,
        "created_searches": [{"id": s["id"], "query": s["query"], "group_name": s.get("group_name")} for s in active_searches],
        "memory": db.get_advisor_memory(target_scope),
        "messages": msgs,
        "model": ai.model_info(used_model) if used_model else _latest_message_model(msgs),
    }


def maybe_run_daily_briefing_async(scope_key: str) -> None:
    """Startet das tägliche Berater-Briefing maximal 1× alle 20 Stunden im Hintergrund."""
    if not scope_key or scope_key.startswith("draft:") or not (get_config().get("ai") or {}).get("gemini_api_key"):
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
