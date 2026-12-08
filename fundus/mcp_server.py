"""MCP-Server für Fund (Stdio & Streamable HTTP `/mcp`): gibt Antigravity/Neon vollen Lese- & Schreibzugriff."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

from . import APP_VERSION_NAME, advisor, ai, archive, area, db, runner, scoring, views
from .config import get_config

PROTOCOL_VERSION = "2025-03-26"
REPO_ROOT = Path(__file__).resolve().parent.parent


def _trigger_scan(search_id: int | None = None) -> str:
    """Startet einen Scan bevorzugt über den laufenden Fund-Webserver, sonst direkt im Hintergrund."""
    if not os.environ.get("FUNDUS_CONFIG"):
        port = int((get_config().get("web") or {}).get("port", 8100))
        url = f"http://127.0.0.1:{port}/search/{search_id}/run" if search_id else f"http://127.0.0.1:{port}/run"
        try:
            r = httpx.post(url, timeout=4.0, follow_redirects=False)
            if r.status_code < 400:
                return f"Scan auf Live-Server gestartet ({url})"
        except Exception:
            pass
    runner.run_in_background("manuell", [search_id] if search_id else None)
    return "Scan im Hintergrund gestartet"


def _trigger_ai(search_id: int) -> None:
    if not os.environ.get("FUNDUS_CONFIG"):
        port = int((get_config().get("web") or {}).get("port", 8100))
        try:
            r = httpx.post(f"http://127.0.0.1:{port}/search/{search_id}/ai", timeout=4.0, follow_redirects=False)
            if r.status_code < 400:
                return
        except Exception:
            pass
    ai.start_background_evaluation(search_id)


def _offer_summary(o: dict, hit: dict | None = None, desc_limit: int = 400) -> dict:
    item = {
        "key": o["key"],
        "title": o["title"],
        "platform": o["platform"],
        "pay_chf": o["pay"],
        "price": o.get("price"),
        "currency": o.get("currency"),
        "value_chf": o.get("value"),
        "ratio": o.get("ratio"),
        "front": o["front"],
        "score": o.get("score"),
        "tier": o.get("tier"),
        "condition": o.get("cond"),
        "year": o.get("year"),
        "req": o.get("req"),
        "req_note": o.get("req_note"),
        "delivery": o.get("delivery"),
        "breakdown": o.get("breakdown"),
        "location": o.get("location"),
        "set_items": o.get("set_items"),
        "img_note": o.get("img_note"),
        "favorite": o.get("favorite"),
        "unverified": o.get("unverified"),
        "cheap_risk": o.get("cheap_risk"),
        "bidding": o.get("bidding"),
        "bid_chf": o.get("bid_chf"),
        "auction_limit": o.get("limit"),
        "ends_at": o.get("ends_at"),
        "ko": o.get("ko"),
        "new": o.get("new"),
        "spec": o.get("spec"),
        "fair_est": o.get("fair_est"),
        "bid_ratio": o.get("bid_ratio"),
        "reason": o.get("reason"),
    }
    if hit:
        item["url"] = hit.get("url")
        if hit.get("ai_reason"):
            item["ai_reason"] = hit["ai_reason"]
        if hit.get("description_full"):
            item["description"] = " ".join(str(hit["description_full"]).split())[:desc_limit]
        if hit.get("seller_chat"):
            item["seller_chat"] = str(hit["seller_chat"])[:300]
    return item


def _tool_get_overview(_args: dict) -> dict:
    searches = db.list_searches()
    grp_settings = db.all_group_settings()
    out_searches = []
    for s in searches:
        v = views.build(s["id"])
        top = [
            {"key": o["key"], "title": o["title"], "pay_chf": o["pay"], "score": o.get("score"),
             "tier": o.get("tier"), "cond": o.get("cond"), "year": o.get("year"), "spec": o.get("spec"), "favorite": o.get("favorite")}
            for o in v["offers"] if not o["ko"]
        ][:3]
        mem = db.get_advisor_memory(advisor.scope_key_for_search(s))
        out_searches.append({
            "id": s["id"],
            "query": s["query"],
            "active": bool(s.get("active", 1)),
            "group_name": s.get("group_name"),
            "alt_queries": s.get("alt_queries") or [],
            "exclude": s.get("exclude") or "",
            "min_price": s.get("min_price"),
            "max_price": s.get("max_price"),
            "require_shipping": bool(s.get("require_shipping")),
            "area_places": area.places_for_search(s, fallback=False),
            "near_km": s.get("near_km"),
            "requirements": s.get("requirements") or "",
            "effective_requirements": db.effective_requirements(s),
            "market_price": round(s["market_price"]) if s.get("market_price") else None,
            "new_price": round(s["new_price"]) if s.get("new_price") else None,
            "unseen": s.get("unseen", 0),
            "open_count": v["counts"]["open"] - v["counts"]["ko"],
            "front_count": v["counts"]["front"],
            "top_deals": top,
            "advisor_preferences": mem.get("preferences") or "",
            "last_briefing_at": mem.get("last_briefing_at"),
        })
    groups = []
    seen_grp = set()
    for s in searches:
        g = (s.get("group_name") or "").strip()
        if not g or g.lower() in seen_grp:
            continue
        seen_grp.add(g.lower())
        gs = grp_settings.get(g.lower()) or {}
        mem = db.get_advisor_memory(f"g:{g.lower()}")
        groups.append({
            "group_name": gs.get("group_name") or g,
            "scope_key": f"g:{g.lower()}",
            "search_ids": [x["id"] for x in searches if (x.get("group_name") or "").strip().lower() == g.lower()],
            "requirements": gs.get("requirements") or "",
            "advisor_preferences": mem.get("preferences") or "",
            "last_briefing_at": mem.get("last_briefing_at"),
        })
    return {
        "scan_running": runner.is_running(),
        "ai_running": ai.AI_RUNNING,
        "searches": out_searches,
        "groups": groups,
    }


def _tool_get_offers(args: dict) -> dict:
    sid = int(args["search_id"])
    include_ko = bool(args.get("include_ko", False))
    limit = max(1, min(100, int(args.get("limit", 30))))
    s = db.get_search(sid)
    if not s:
        raise ValueError(f"Suche {sid} nicht gefunden")
    v = views.build(sid)
    hits_by_key = {h["key"]: h for h in db.hits_for_search(sid, limit=5000)}
    offers = [o for o in v["offers"] if include_ko or not o["ko"]][:limit]
    return {
        "search": {
            "id": s["id"],
            "query": s["query"],
            "alt_queries": s.get("alt_queries") or [],
            "exclude": s.get("exclude") or "",
            "min_price": s.get("min_price"),
            "max_price": s.get("max_price"),
            "require_shipping": bool(s.get("require_shipping")),
            "near_place": s.get("near_place"),
            "near_km": s.get("near_km"),
            "group_name": s.get("group_name"),
            "requirements": s.get("requirements") or "",
            "effective_requirements": db.effective_requirements(s),
            "market_price": v["search"].get("market"),
            "new_price": v["search"].get("new_price"),
        },
        "counts": v["counts"],
        "offers": [_offer_summary(o, hits_by_key.get(o["key"])) for o in offers],
    }


def _tool_get_group_offers(args: dict) -> dict:
    group_name = str(args["group_name"]).strip()
    limit = max(1, min(40, int(args.get("limit_per_search", 12))))
    scope_key = f"g:{group_name.lower()}"
    label, searches = advisor.searches_for_scope(scope_key)
    if not searches:
        raise ValueError(f"Gruppe «{group_name}» nicht gefunden")
    gs = db.get_group_settings(group_name)
    mem = db.get_advisor_memory(scope_key)
    items = []
    for s in searches:
        v = views.build(s["id"])
        hits_by_key = {h["key"]: h for h in db.hits_for_search(s["id"], limit=5000)}
        offers = [o for o in v["offers"] if not o["ko"]][:limit]
        items.append({
            "search_id": s["id"],
            "query": s["query"],
            "market_price": v["search"].get("market"),
            "new_price": v["search"].get("new_price"),
            "offers": [_offer_summary(o, hits_by_key.get(o["key"]), desc_limit=260) for o in offers],
        })
    return {
        "group_name": label,
        "scope_key": scope_key,
        "group_requirements": (gs or {}).get("requirements") or "",
        "advisor_memory": mem,
        "searches": items,
    }


def _tool_create_search(args: dict) -> dict:
    query = str(args["query"]).strip()
    if not query:
        raise ValueError("query darf nicht leer sein")
    sid = db.save_search({
        "query": query,
        "exclude": str(args.get("exclude") or "").strip(),
        "min_price": args.get("min_price"),
        "max_price": args.get("max_price"),
        "requirements": str(args.get("requirements") or "").strip(),
        "group_name": (str(args["group_name"]).strip() if args.get("group_name") else None),
        "require_shipping": bool(args.get("require_shipping", False)),
        "near_place": (str(args["near_place"]).strip() if args.get("near_place") else None),
        "near_km": args.get("near_km"),
        "allow_sets": True,
    })
    alts = [str(x).strip() for x in (args.get("alt_queries") or []) if str(x).strip()]
    if alts:
        db.set_alt_queries(sid, alts)
    scan_msg = _trigger_scan(sid) if args.get("trigger_scan", True) else "Kein sofortiger Scan"
    return {"ok": True, "search": db.get_search(sid), "scan": scan_msg}


def _tool_update_search(args: dict) -> dict:
    sid = int(args["search_id"])
    existing = db.get_search(sid)
    if not existing:
        raise ValueError(f"Suche {sid} nicht gefunden")
    updated = dict(existing)
    rescan = False
    reeval = False

    if "query" in args and args["query"] is not None and str(args["query"]).strip():
        q = str(args["query"]).strip()
        if q != existing["query"]:
            updated["query"] = q
            rescan = True
    if "exclude" in args and args["exclude"] is not None:
        exc = str(args["exclude"]).strip()
        if exc != (existing.get("exclude") or ""):
            updated["exclude"] = exc
            rescan = True
    if "min_price" in args:
        updated["min_price"] = args["min_price"]
        if updated["min_price"] != existing.get("min_price"):
            rescan = True
    if "max_price" in args:
        updated["max_price"] = args["max_price"]
        if updated["max_price"] != existing.get("max_price"):
            rescan = True
    if "requirements" in args and args["requirements"] is not None:
        req = str(args["requirements"]).strip()
        if req != (existing.get("requirements") or ""):
            updated["requirements"] = req
            reeval = True
    if "group_name" in args:
        updated["group_name"] = (str(args["group_name"]).strip() if args["group_name"] else None)
    if "require_shipping" in args and args["require_shipping"] is not None:
        updated["require_shipping"] = bool(args["require_shipping"])
    if "near_place" in args:
        updated["near_place"] = (str(args["near_place"]).strip() if args["near_place"] else None)
    if "near_km" in args:
        updated["near_km"] = args["near_km"]

    db.save_search(updated, search_id=sid)

    was_reject, now_reject = area.rejects_pickup(existing), area.rejects_pickup(updated)
    ship_changed = False
    if was_reject != now_reject:
        for h in db.hits_for_search(sid, limit=5000):
            if was_reject and h.get("ai_reason") == db.NO_SHIPPING:
                db.reset_hit_ai(sid, h["key"])
                ship_changed = True
                reeval = True
            elif now_reject and h.get("ai_relevant") == 1 and (h.get("ship_flag") or h.get("ai_shipping")) == "nein":
                db.set_hit_relevant(sid, h["key"], False, db.NO_SHIPPING)
                ship_changed = True

    if "alt_queries" in args and args["alt_queries"] is not None:
        alts = [str(x).strip() for x in args["alt_queries"] if str(x).strip()]
        if alts != (existing.get("alt_queries") or []):
            db.set_alt_queries(sid, alts)
            rescan = True
    if "active" in args and args["active"] is not None:
        db.set_search_active(sid, bool(args["active"]))

    if reeval:
        if "requirements" in args and args["requirements"] is not None and str(args["requirements"]).strip() != (existing.get("requirements") or ""):
            db.reset_search_ai(sid)
        _trigger_ai(sid)
    scan_msg = None
    if rescan or args.get("trigger_scan"):
        scan_msg = _trigger_scan(sid)
    elif (ship_changed or updated.get("exclude") != existing.get("exclude")
          or updated.get("max_price") != existing.get("max_price")
          or updated.get("near_km") != existing.get("near_km")
          or updated.get("near_place") != existing.get("near_place")):
        scoring.rescore_search(sid)
    return {"ok": True, "search": db.get_search(sid), "reevaluated": reeval, "scan": scan_msg}


def _tool_delete_search(args: dict) -> dict:
    sid = int(args["search_id"])
    s = db.get_search(sid)
    if not s:
        raise ValueError(f"Suche {sid} nicht gefunden")
    archive.snapshot(sid)
    db.delete_search(sid)
    return {"ok": True, "deleted_id": sid, "query": s["query"]}


def _tool_manage_group(args: dict) -> dict:
    name = str(args["group_name"]).strip()[:60]
    rename_from = (str(args["rename_from"]).strip().lower() if args.get("rename_from") else "")
    if "search_ids" in args and args["search_ids"] is not None:
        ids = {int(i) for i in args["search_ids"]}
        changes = {}
        for s in db.list_searches():
            if name and s["id"] in ids:
                changes[s["id"]] = name
            elif rename_from and (s.get("group_name") or "").strip().lower() == rename_from:
                changes[s["id"]] = ""
        db.set_search_groups(changes)
    if rename_from and rename_from != name.lower():
        db.rename_group_settings(rename_from, name)
    if name and "requirements" in args and args["requirements"] is not None:
        old_gs = db.get_group_settings(name)
        old_req = (old_gs.get("requirements") or "") if old_gs else ""
        new_req = str(args["requirements"]).strip()
        db.save_group_settings(name, new_req)
        if old_req != new_req:
            for s in db.list_searches():
                if (s.get("group_name") or "").strip().lower() == name.lower():
                    db.reset_search_ai(s["id"])
                    _trigger_ai(s["id"])
    return {"ok": True, "group": db.get_group_settings(name), "scope_key": f"g:{name.lower()}"}


def _tool_mark_offer(args: dict) -> dict:
    sid = int(args["search_id"])
    key = str(args["listing_key"]).strip()
    action = str(args["action"]).strip()
    note = str(args.get("note") or "").strip()
    if not db.get_search(sid):
        raise ValueError(f"Suche {sid} nicht gefunden")
    if action in ("favorite", "unfavorite"):
        val = 1 if action == "favorite" else 0
        with db.connect() as c:
            cur = c.execute("UPDATE hits SET favorite = ?, is_new = 0 WHERE search_id = ? AND listing_key = ?",
                            (val, sid, key))
            if cur.rowcount == 0:
                raise ValueError(f"Treffer {key} in Suche {sid} nicht gefunden")
    elif action == "hide":
        db.hide_hit(sid, key)
        db.add_manual_feedback(sid, key)
        scoring.rescore_search(sid)
    elif action == "defective":
        reason = f"{db.DEFECTIVE} – {note}" if note else db.DEFECTIVE
        with db.connect() as c:
            c.execute(
                "UPDATE hits SET ai_relevant = 0, ai_condition = 'defekt', ai_reason = ?, is_new = 0 "
                "WHERE search_id = ? AND listing_key = ?",
                (reason, sid, key),
            )
        scoring.rescore_search(sid)
    elif action == "restore":
        db.set_hit_relevant(sid, key, True, "Manuell eingeblendet")
        db.remove_manual_feedback(sid, key)
        scoring.rescore_search(sid)
    else:
        raise ValueError(f"Unbekannte action: {action}")
    return {"ok": True, "search_id": sid, "listing_key": key, "action": action}


def _tool_save_advisor_briefing(args: dict) -> dict:
    scope_key = str(args["scope_key"]).strip()
    briefing = str(args["briefing"]).strip()
    if not scope_key or not briefing:
        raise ValueError("scope_key und briefing erforderlich")
    questions = advisor._clean_questions(args.get("questions")) if args.get("questions") is not None else None
    prefs = str(args["preferences"]).strip()[:300] if args.get("preferences") is not None else None
    summary = str(args["summary"]).strip()[:300] if args.get("summary") is not None else None
    db.save_advisor_memory(
        scope_key,
        summary=summary,
        preferences=prefs,
        last_briefing=briefing,
        last_questions=questions,
        touch_briefing=True,
    )
    db.add_advisor_message(scope_key, "assistant", briefing, questions or [])
    return {"ok": True, "scope_key": scope_key, "memory": db.get_advisor_memory(scope_key)}


def _tool_get_advisor_state(args: dict) -> dict:
    scope_key = str(args["scope_key"]).strip()
    return {
        "scope_key": scope_key,
        "memory": db.get_advisor_memory(scope_key),
        "messages": db.list_advisor_messages(scope_key, limit=20),
    }


def _tool_trigger_scan(args: dict) -> dict:
    sid = int(args["search_id"]) if args.get("search_id") is not None else None
    return {"ok": True, "status": _trigger_scan(sid)}


def _tool_get_status(_args: dict) -> dict:
    evaluated, total = db.get_ai_progress()
    health = None
    if not os.environ.get("FUNDUS_CONFIG"):
        port = int((get_config().get("web") or {}).get("port", 8100))
        try:
            r = httpx.get(f"http://127.0.0.1:{port}/api/health", timeout=2.5)
            if r.status_code == 200:
                health = r.json()
        except Exception:
            pass
    return {
        "version": APP_VERSION_NAME,
        "scan_running": runner.is_running(),
        "scan_progress": runner.progress(),
        "ai_running": ai.AI_RUNNING,
        "ai_progress": {"evaluated": evaluated, "total": total},
        "last_runs": db.last_runs(5),
        "server_health": health,
    }


TOOLS: list[tuple[dict[str, Any], Any]] = [
    (
        {
            "name": "fund_get_overview",
            "description": "Gibt eine Übersicht aller Fund-Suchen und Entweder-oder-Gruppen inkl. Top-3-Deals, Markt-/Neupreisen und Filterregeln zurück.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        _tool_get_overview,
    ),
    (
        {
            "name": "fund_get_offers",
            "description": "Lädt die Angebote einer konkreten Suche (inkl. Endpreis, fairem Wert, Zustand, Jahrgang, Anforderungen, Beschreibung und URL).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "search_id": {"type": "integer", "description": "ID der Suche"},
                    "include_ko": {"type": "boolean", "description": "Auch K.o.-Treffer zurückgeben (Standard false)"},
                    "limit": {"type": "integer", "description": "Maximale Anzahl Angebote (Standard 30, max 100)"},
                },
                "required": ["search_id"],
            },
        },
        _tool_get_offers,
    ),
    (
        {
            "name": "fund_get_group_offers",
            "description": "Vergleicht die Top-Angebote über alle Suchen einer Entweder-oder-Gruppe inkl. Gruppen-Filter und Berater-Gedächtnis.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "group_name": {"type": "string", "description": "Name der Gruppe"},
                    "limit_per_search": {"type": "integer", "description": "Angebote pro Suche (Standard 12)"},
                },
                "required": ["group_name"],
            },
        },
        _tool_get_group_offers,
    ),
    (
        {
            "name": "fund_create_search",
            "description": "Legt eine neue Suche in Fund an (inkl. Alternativbegriffen, Ausschlüssen, Preisrahmen, KI-Filterung und Gruppe) und startet optional den Scan.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Haupt-Suchbegriff"},
                    "alt_queries": {"type": "array", "items": {"type": "string"}, "description": "Alternative Suchbegriffe"},
                    "exclude": {"type": "string", "description": "Kommagetrennte Ausschlusswörter"},
                    "min_price": {"type": ["number", "null"]},
                    "max_price": {"type": ["number", "null"]},
                    "requirements": {"type": "string", "description": "Freitext für die KI-Filterung"},
                    "group_name": {"type": ["string", "null"], "description": "Name der Entweder-oder-Gruppe"},
                    "require_shipping": {"type": "boolean", "description": "Nur mit Versand (Abholung nur im Umkreis, falls near_km gesetzt; Standard false)"},
                    "near_place": {"type": ["string", "null"], "description": "Abhol-Zentrum (z.B. Winterthur)"},
                    "near_km": {"type": ["number", "null"], "description": "Umkreis in km"},
                    "trigger_scan": {"type": "boolean", "description": "Scan sofort starten (Standard true)"},
                },
                "required": ["query"],
            },
        },
        _tool_create_search,
    ),
    (
        {
            "name": "fund_update_search",
            "description": "Passt eine bestehende Suche gezielt an (Suchbegriff, Alternativen, Ausschlüsse, Preisrahmen, KI-Filterung, Gruppe, aktiv/pausiert).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "search_id": {"type": "integer"},
                    "query": {"type": "string"},
                    "alt_queries": {"type": "array", "items": {"type": "string"}},
                    "exclude": {"type": "string"},
                    "min_price": {"type": ["number", "null"]},
                    "max_price": {"type": ["number", "null"]},
                    "requirements": {"type": "string"},
                    "group_name": {"type": ["string", "null"]},
                    "require_shipping": {"type": "boolean", "description": "Nur mit Versand (Abholung nur im Umkreis, falls near_km gesetzt)"},
                    "near_place": {"type": ["string", "null"], "description": "Abhol-Zentrum (z.B. Winterthur)"},
                    "near_km": {"type": ["number", "null"], "description": "Umkreis in km"},
                    "active": {"type": "boolean"},
                    "trigger_scan": {"type": "boolean"},
                },
                "required": ["search_id"],
            },
        },
        _tool_update_search,
    ),
    (
        {
            "name": "fund_delete_search",
            "description": "Archiviert und löscht eine Suche endgültig (nur verwenden, wenn der Nutzer es wünscht).",
            "inputSchema": {
                "type": "object",
                "properties": {"search_id": {"type": "integer"}},
                "required": ["search_id"],
            },
        },
        _tool_delete_search,
    ),
    (
        {
            "name": "fund_manage_group",
            "description": "Erstellt oder bearbeitet eine Entweder-oder-Gruppe, ordnet Suchen zu und setzt gemeinsame Gruppen-KI-Filter.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "group_name": {"type": "string"},
                    "search_ids": {"type": "array", "items": {"type": "integer"}},
                    "requirements": {"type": "string"},
                    "rename_from": {"type": "string"},
                },
                "required": ["group_name"],
            },
        },
        _tool_manage_group,
    ),
    (
        {
            "name": "fund_mark_offer",
            "description": "Markiert ein Inserat in einer Suche als Favorit, ausgeblendet, defekt oder stellt es wieder her.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "search_id": {"type": "integer"},
                    "listing_key": {"type": "string"},
                    "action": {"type": "string", "enum": ["favorite", "unfavorite", "hide", "defective", "restore"]},
                    "note": {"type": "string", "description": "Kurzer Hinweis (z.B. warum defekt)"},
                },
                "required": ["search_id", "listing_key", "action"],
            },
        },
        _tool_mark_offer,
    ),
    (
        {
            "name": "fund_save_advisor_briefing",
            "description": "Speichert Analyse-Fazit, gelernte Präferenzen und Check-Fragen im KI-Berater-Gedächtnis (sofort in der Fund-App sichtbar).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "scope_key": {"type": "string", "description": "z.B. 's:17' oder 'g:kitebar'"},
                    "briefing": {"type": "string", "description": "Kurzes deutsches Fazit"},
                    "preferences": {"type": "string", "description": "Gelernte Filter-Präferenzen für künftige Scans"},
                    "summary": {"type": "string", "description": "Kompakter Markt-/Kaufstand"},
                    "questions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "q": {"type": "string"},
                                "options": {"type": "array", "items": {"type": "string"}},
                            },
                            "required": ["q"],
                        },
                    },
                },
                "required": ["scope_key", "briefing"],
            },
        },
        _tool_save_advisor_briefing,
    ),
    (
        {
            "name": "fund_get_advisor_state",
            "description": "Liest gespeichertes Berater-Gedächtnis und letzte Chat-Nachrichten (inkl. Nutzer-Antworten aus der Fund-App).",
            "inputSchema": {
                "type": "object",
                "properties": {"scope_key": {"type": "string", "description": "z.B. 's:17' oder 'g:kitebar'"}},
                "required": ["scope_key"],
            },
        },
        _tool_get_advisor_state,
    ),
    (
        {
            "name": "fund_trigger_scan",
            "description": "Startet einen manuellen Scan für eine einzelne Suche oder alle aktiven Suchen.",
            "inputSchema": {
                "type": "object",
                "properties": {"search_id": {"type": ["integer", "null"]}},
            },
        },
        _tool_trigger_scan,
    ),
    (
        {
            "name": "fund_get_status",
            "description": "Zeigt Laufstatus, KI-Fortschritt, letzte Scan-Läufe und Live-Server-Health.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        _tool_get_status,
    ),
]

_TOOL_MAP = {spec["name"]: fn for spec, fn in TOOLS}


def handle_jsonrpc(req: dict[str, Any]) -> dict[str, Any] | None:
    """Verarbeitet genau eine JSON-RPC 2.0 Anfrage; gibt None bei Notifications ohne id zurück."""
    if not isinstance(req, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params") if isinstance(req.get("params"), dict) else {}

    if method == "notifications/initialized" or (isinstance(method, str) and method.startswith("notifications/") and req_id is None):
        return None
    if method == "initialize":
        result = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "fund", "version": APP_VERSION_NAME},
        }
        return {"jsonrpc": "2.0", "id": req_id, "result": result}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": [spec for spec, _ in TOOLS]}}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        fn = _TOOL_MAP.get(name)
        if fn is None:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"Unknown tool: {name}"}}
        try:
            payload = fn(args)
            res = {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": False}
        except Exception as exc:
            res = {"content": [{"type": "text", "text": f"Fehler: {exc}"}], "isError": True}
        return {"jsonrpc": "2.0", "id": req_id, "result": res}
    if req_id is None:
        return None
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def _forward_to_live_server(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Leitet Live-Tool-Aufrufe über den laufenden Fund-Webserver `/mcp`, damit lange Stdio-Prozesse nie veralten."""
    if os.environ.get("FUNDUS_CONFIG") or not isinstance(msg, dict):
        return None
    if msg.get("method") not in ("tools/call", "tools/list"):
        return None
    port = int((get_config().get("web") or {}).get("port", 8100))
    try:
        r = httpx.post(f"http://127.0.0.1:{port}/mcp", json=msg, timeout=60.0)
        if r.status_code == 200:
            data = r.json()
            if isinstance(data, dict) and ("result" in data or "error" in data):
                return data
    except Exception:
        pass
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fund MCP-Server (Stdio JSON-RPC)")
    parser.add_argument("--tool", help="Einzelnes Tool direkt testen und Ergebnis ausgeben")
    parser.add_argument("--args", default="{}", help="JSON-Argumente für --tool")
    ns = parser.parse_args(argv)

    if not os.environ.get("FUNDUS_CONFIG"):
        os.chdir(REPO_ROOT)
    db.init_db()

    if ns.tool:
        resp = handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": ns.tool, "arguments": json.loads(ns.args)}})
        print(json.dumps(resp, ensure_ascii=False, indent=2))
        return 0

    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError as exc:
            out = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        resp = _forward_to_live_server(msg) or handle_jsonrpc(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
