import base64
import hashlib
import json
import logging
import re
import threading
import httpx
import time
from datetime import datetime
import random

from . import area, db
from .config import get_config
from .adapters import all_adapters, adapter_for_source
from .adapters.base import GoneError, fetch_html, proxy
from .adapters.extract import extract_description_from_page, listing_images, shipping_from_page, status_from_page
from . import scoring
from .matching import excluded, matches_negative_feedback, matches_search, words
from .notify import image_url, notify_top_hits

log = logging.getLogger(__name__)
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models"

MODELS_FAST = ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-flash-lite-latest")
MODELS_SMART = ("gemini-3.5-flash", "gemini-3-flash-preview", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite")
MODELS_PRO = ("gemini-3.1-pro-preview", "gemini-3.5-flash", "gemini-3-flash-preview", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite")

MODEL_COOLDOWN_SEC = 300.0
_model_cooldown: dict[str, float] = {}
_cooldown_lock = threading.Lock()
_last_model_tls = threading.local()


def _cooldown_for_429(resp: httpx.Response | None) -> float:
    retry_after = 0.0
    if resp is not None:
        raw = resp.headers.get("Retry-After") or ""
        try:
            retry_after = float(raw)
        except ValueError:
            retry_after = 0.0
    return max(MODEL_COOLDOWN_SEC, min(retry_after, 1800.0))


def _select_active_models(models: tuple[str, ...]) -> list[str]:
    now_m = time.monotonic()
    with _cooldown_lock:
        active = [m for m in models if _model_cooldown.get(m, 0.0) <= now_m]
        if active:
            return active
        # Alle Modelle im Cooldown: nur das am frühesten frei werdende Modell testen statt alle 3–5 zu fluten
        return [min(models, key=lambda m: _model_cooldown.get(m, 0.0))] if models else []


def clear_last_model() -> None:
    _last_model_tls.model = None


def last_model() -> str | None:
    return getattr(_last_model_tls, "model", None)


def model_info(model: str | None) -> dict:
    """Liefert Anzeigename und Pro-Status zu einer Gemini-Modell-ID."""
    name = (model or "").strip().removeprefix("models/")
    if not name:
        return {"name": "", "label": "", "is_pro": False, "tier": ""}
    parts = [p for p in name.split("-") if p.lower() not in ("preview", "latest")]
    is_pro = "pro" in [p.lower() for p in parts]
    low = name.lower()
    tier = "Pro" if is_pro else ("Lite" if "lite" in low else ("Flash" if "flash" in low else "KI"))
    tokens: list[str] = []
    i = 0
    while i < len(parts):
        p = parts[i]
        if p.lower() == "flash" and i + 1 < len(parts) and parts[i + 1].lower() == "lite":
            tokens.append("Flash-Lite")
            i += 2
            continue
        tokens.append(p.capitalize() if p.isalpha() else p)
        i += 1
    return {"name": name, "label": " ".join(tokens), "is_pro": is_pro, "tier": tier}


def _advisor_prefs(search: dict | None) -> str:
    """Liest gelernte Nutzer-Präferenzen aus dem KI-Berater (Gruppe hat Vorrang, sonst Suche)."""
    if not search:
        return ""
    grp = (search.get("group_name") or "").strip().lower()
    if grp:
        mem = db.get_advisor_memory(f"g:{grp}")
        if mem.get("preferences"):
            return mem["preferences"]
    if search.get("id"):
        mem = db.get_advisor_memory(f"s:{search['id']}")
        return mem.get("preferences") or ""
    return ""


def _gemini_headers(api_key: str) -> dict:
    # Schlüssel im Header statt in der URL – URLs landen in Logs und Fehlermeldungen
    return {"x-goog-api-key": api_key}


_NO_SHIP = ("kein versand", "nur abholung", "nur selbstabholung", "no shipping", "collection only", "pickup only", "pas d'envoi", "solo ritiro", "non spedisco", "ingen frakt")
CONDITIONS = ("neu", "neuwertig", "sehr gut", "gut", "gebraucht", "defekt", "unbekannt")

FACTS_INSTRUCTION = """Antworte AUSSCHLIESSLICH mit gültigem JSON: ein Array mit einem Objekt pro Inserat, Felder:
- key: (string) der Inserat-Key
- relevant: (boolean) ist es wirklich das gesuchte Produkt (nicht Zubehör, Ersatzteil, anderes Modell)?
- reason: (string) ein Satz: warum (nicht) relevant, plus Auffälliges (Mängel, Set-Inhalt, Alter, Rechnung)
- condition: einer von "neu", "neuwertig", "sehr gut", "gut", "gebraucht", "defekt", "unbekannt".
  WICHTIG: Setze zwingend "defekt" bei jedem Funktionsdefekt, Display-/Bildschirmschaden, Glasbruch, Streifen,
  Wasserschaden, Tastatur-/Akku-Defekt, iCloud-/MDM-/BIOS-Sperre, «Bastler», «Ersatzteilspender» oder «ungeprüft».
  Wenn description leer ist, schätze condition NIEMALS optimistisch als "gut" oder "sehr gut", ausser der Titel oder
  platform_condition belegt es klar – sonst bleibt condition "unbekannt".
- shipping: "ja" (Versand angeboten), "nein" (nur Abholung) oder "unbekannt".
  WICHTIG: Ist `platform_shipping` im Inserat gesetzt ("ja" oder "nein"), übernimmt shipping zwingend diesen Plattform-Fakt; `location` ist der verbindliche Standort des Inserats.
- shipping_cost: (number oder null) Versandkosten, nur wenn im Inserat genannt, in der Währung des Inserats
- year: (integer oder null) Modelljahr bzw. Kaufjahr, nur wenn im Inserat genannt
- set_items: (string oder null) wenn das Inserat neben dem gesuchten Produkt noch weitere wertige Teile enthält
  (Bundle/Set, z.B. "inkl. Babyschale & Fusssack" oder "2 Kites 9 & 11 m + Trust Bar"); sonst null
- single_price: (number oder null) NUR setzen, wenn der Verkäufer im Text ausdrücklich einen Einzelpreis für das
  gesuchte Produkt allein nennt (oder bei mehreren gleichartigen Hauptprodukten). Bei Komplett-Bundles ohne genannten
  Einzelpreis bleibt single_price null (damit der reale Paketpreis sichtbar bleibt).
- size: Versandgrösse des Inserats, verpackt (bei Sets alles zusammen): "S" (Päckchen bis 35×25×10 cm),
  "M" (bis 60×30×15 cm), "L" (bis 120×60×60 cm und 31 kg), "XL" (sperrig, bis 200 cm lang),
  "fracht" (Möbel o.ä., zu gross oder schwer für ein Paket)
- weight_kg: (number) geschätztes Versandgewicht in kg
- single_price_estimated: (boolean) true, wenn single_price geschätzt und nicht direkt im Text genannt ist
- req: nur wenn KI-Filterung (freie Nutzervorgaben) gesetzt ist: "ja" (alle harten Vorgaben klar erfüllt),
  "nein" (mindestens eine harte Vorgabe/Ausschluss klar verletzt) oder "unklar" (wichtige Angabe fehlt im Inserat); sonst null.
  Standort-/Lieferweg-Vorgaben (z.B. Versandpflicht oder maximaler Abhol-Umkreis) immer anhand von `platform_shipping`, `location` und Text prüfen; verstösst ein reines Abholangebot weit ausserhalb gegen eine solche Vorgabe, zwingend req = "nein" (mit kurzem req_note, z.B. "Nur Abholung in 10119 Prenzlauer Berg").
- req_note: (string oder null) ganz kurze, präzise Zusammenfassung zu den Vorgaben der KI-Filterung (max. 120 Zeichen),
  z.B. "140 × 80 cm, ausziehbar" oder "nur 120 cm (gesucht 130–150)" oder "Länge fehlt"
- scam: (boolean) true bei klaren Hinweisen auf Betrug in Beschreibung oder seller_chat, z.B. Vorauskasse per
  Freunde-Zahlung, Kontakt nur über WhatsApp/E-Mail, Kurierdienst-Masche oder ein Vermerk wie «Betrug»; sonst false
Bewerte NICHT, ob der Preis gut ist – das rechnet das Programm selbst."""


def _facts_prompt(search: dict, items: list[dict]) -> str:
    aka = f" (auch genannt: {', '.join(search['alt_queries'])})" if search.get("alt_queries") else ""
    prompt = f"""Ich suche: '{search["query"]}'{aka}. Lies die Inserate und liefere Fakten pro Inserat.
Fehltreffer (mehrdeutige Begriffe, blosses Zubehör/Ersatzteile OHNE das gesuchte Hauptprodukt, anderes Modell/Grösse) → relevant = false.
Produkt-Bundles/Sets MIT dem gesuchten Hauptprodukt (z.B. Kinderwagen-Bundle mit Babyschale, Fusssack oder anderem wertigen Zubehör, Kamera + Objektiv, Kite + Bar) sind IMMER relevant = true – niemals ausfiltern, sondern in set_items kurz benennen.
Zahlen im Suchtext sind verbindlich (Bildschirmgrösse, Modellnummer, Generation, Grösse): nennt das Inserat dafür
einen anderen Wert – z.B. 14 Zoll bei gesuchten 16, «Pro 3» bei gesuchtem «Pro 4», 12 m bei gesuchten 9 m –
→ relevant = false. Technische Angaben wie «16 GB» sind keine Modellgrösse.
"""
    eff_req = db.effective_requirements(search)
    prefs = _advisor_prefs(search)
    combined_req = eff_req
    if prefs:
        combined_req = (f"{eff_req}\nGelernte Präferenzen des Nutzers: {prefs}" if eff_req else f"Gelernte Präferenzen des Nutzers: {prefs}")
    if combined_req:
        prompt += f"""KI-Filterung (freie Vorgaben des Nutzers): «{combined_req}»
Der Text kann ganz frei und unstrukturiert formuliert sein (mehrere Kriterien, harte Muss-Bedingungen, Ausschlüsse/Dealbreaker, aber auch weiche Wünsche wie «gerne», «lieber», «ideal»).
Zerlege die Vorgaben gedanklich in einzelne Punkte und prüfe JEDES Inserat einzeln sehr sorgfältig und clever anhand von Titel, Beschreibung, Preis/Set-Inhalt und Verkäufer-Chat:
- Rechne Einheiten, Formate, Synonyme und implizite Hinweise mit ein (z.B. 1,4 m = 140 cm; «140x80» bei Tischen = Länge × Breite; Modelljahre/Generationen, Widersprüche zwischen Titel und Beschreibung).
- Harte Muss-Vorgabe oder Ausschluss klar verletzt → req = "nein", req_note nennt knapp das verletzte Kriterium/den gefundenen Wert.
- Alle harten Vorgaben klar erfüllt (weiche Wünsche sind Bonus, kein Ausschluss) → req = "ja", req_note fasst die geprüften Kernfakten knapp zusammen (inkl. auffälliger Hinweise zu weichen Wünschen).
- Mindestens eine harte Vorgabe im Inserat nicht überprüfbar und keine verletzt → req = "unklar", req_note nennt konkret, welche Angabe fehlt.
- reason enthält ein kurzes, kluges 1-Satz-Fazit zum Produkt inkl. Einordnung zur KI-Filterung.
WICHTIG: relevant beurteilt nur, ob es das gesuchte Produkt ist – unabhängig von der KI-Filterung, die wertet das Programm über req selbst aus.
"""
    if search.get("id"):
        seen_fav: set[tuple[str, ...]] = set()
        favs = []
        for item in db.favorites_for_search(search["id"], limit=15):
            sig = tuple(words(item.get("title")))
            if sig and sig in seen_fav:
                continue
            seen_fav.add(sig)
            favs.append(item)
            if len(favs) >= 6:
                break
        if favs:
            prompt += "\nFew-Shot Positivbeispiele (♥ Favoriten → relevant=true, qualitativ ähnlich Gutes hoch einordnen):\n"
            for item in favs:
                p = f"{item['price']:g} {item.get('currency') or 'CHF'}" if item.get("price") is not None else "Preis offen"
                extra = f", {item['img_note']}" if item.get("img_note") else ""
                prompt += f"- [relevant=true] {item['title']} ({p}, {item.get('platform') or ''}{extra})\n"
        seen_fb: set[tuple[str, ...]] = set()
        fb = []
        for item in db.manual_feedback_for_search(search["id"], limit=20):
            sig = tuple(words(item.get("title")))
            if sig and sig in seen_fb:
                continue
            seen_fb.add(sig)
            fb.append(item)
            if len(fb) >= 10:
                break
        if fb:
            prompt += "\nFew-Shot Negativbeispiele (manuell ausgeblendet → ähnliche künftig relevant=false einstufen):\n"
            for item in fb:
                p = f"{item['price']:g} {item.get('currency') or 'CHF'}" if item.get("price") is not None else "Preis offen"
                prompt += f"- [relevant=false] {item['title']} ({p}, {item.get('platform') or ''})\n"
    return prompt + "Inserate:\n" + json.dumps(items, ensure_ascii=False)


def _friendly_gemini_error(exc: Exception | None) -> str:
    """Macht Gemini-API-Fehler für Nutzer lesbar (ohne URLs oder Stacktraces)."""
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code == 429:
            return "Gemini-Limit erreicht (429) – bitte kurz warten und nochmals versuchen"
        if code in (401, 403):
            return "Gemini API-Schlüssel ungültig oder nicht freigeschaltet"
        if code >= 500:
            return "Gemini ist gerade überlastet – bitte gleich nochmals versuchen"
    if isinstance(exc, httpx.TimeoutException):
        return "Gemini antwortet zu langsam (Timeout) – bitte nochmals versuchen"
    return "Gemini derzeit nicht erreichbar – bitte später nochmals versuchen"


def _gemini_json(prompt: str, system_instruction: str, api_key: str,
                 models: tuple[str, ...] = MODELS_FAST,
                 images: list[tuple[str, bytes]] | None = None, timeout: float = 60):
    clear_last_model()
    parts = [{"text": prompt}] + [{"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode()}}
                                  for mime, data in images or []]
    payload = {
        "systemInstruction": {"parts": [{"text": system_instruction}]},
        "contents": [{"parts": parts}],
        "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
    }
    active_models = _select_active_models(models)
    last_exc = None
    for model in active_models:
        for attempt in range(2):  # Zeitüberschreitung oder Überlast (5xx) sind meist nach kurzer Pause weg
            try:
                resp = httpx.post(f"{GEMINI_URL}/{model}:generateContent", json=payload,
                                  headers=_gemini_headers(api_key), timeout=timeout)
                resp.raise_for_status()
                with _cooldown_lock:
                    _model_cooldown.pop(model, None)
                _last_model_tls.model = model
                text = resp.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
                return json.loads(text.removeprefix("```json").removeprefix("```").removesuffix("```").strip())
            except Exception as exc:
                last_exc = exc
                log.info("Gemini %s fehlgeschlagen: %s", model, exc)
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
                    with _cooldown_lock:
                        _model_cooldown[model] = time.monotonic() + _cooldown_for_429(exc.response)
                    break
                transient = isinstance(exc, httpx.TimeoutException) or (
                    isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500)
                if not transient:
                    break
                time.sleep(3 + attempt * 3)
    raise RuntimeError(_friendly_gemini_error(last_exc))


_SCAM_NOTE = re.compile(r"(?<!kein )(?<!keine )(?<!nicht )\b(betrug|betrüg|scam|fake|abzocke|fälschung)", re.I)


def flags_scam(note: str | None) -> bool:
    """Eigener Vermerk im Feld «Antwort des Verkäufers», z.B. «betrugsmasche» – gilt ohne Rückfrage an die KI."""
    return bool(note and _SCAM_NOTE.search(note))


def _store_facts(search: dict, r: dict) -> bool:
    key = r.get("key")
    if not key:
        return False
    relevant = bool(r.get("relevant", True))
    reason = r.get("reason")
    listing = db.get_listing(key) or {}
    if r.get("scam") is True or flags_scam(listing.get("seller_chat")):
        # Ausblenden statt nur abwerten: bei Sortierung nach Preis stünde es sonst trotzdem zuoberst
        relevant, reason = False, f"{db.SCAM} – {reason}" if reason else db.SCAM
    condition = r.get("condition") if r.get("condition") in CONDITIONS else "unbekannt"
    if condition == "unbekannt" and listing.get("platform_condition") in CONDITIONS:
        condition = listing["platform_condition"]
    if relevant and (condition == "defekt" or scoring.is_defective({**listing, "ai_condition": condition, "ai_reason": reason}, search)):
        relevant = False
        reason = f"{db.DEFECTIVE} – {reason}" if reason else db.DEFECTIVE
    shipping = r.get("shipping") if r.get("shipping") in ("ja", "nein", "unbekannt") else "unbekannt"
    shipping = listing.get("ship_flag") or shipping  # Angabe der Plattform schlägt die Schätzung aus dem Text
    if relevant and shipping == "nein" and area.rejects_pickup(search):
        relevant, reason = False, db.NO_SHIPPING
    try:
        single = float(r["single_price"]) if r.get("single_price") is not None else None
    except (TypeError, ValueError):
        single = None
    estimated = bool(single and r.get("single_price_estimated"))
    size = r.get("size") if r.get("size") in ("S", "M", "L", "XL", "fracht") else None
    try:
        weight = float(r["weight_kg"]) if r.get("weight_kg") else None
    except (TypeError, ValueError):
        weight = None
    set_items = str(r["set_items"])[:120] if r.get("set_items") else None
    try:
        year = int(r["year"]) if r.get("year") else None
    except (TypeError, ValueError):
        year = None
    if year is not None and not 1980 <= year <= datetime.now().year + 1:
        year = None
    try:
        ship_cost = float(r["shipping_cost"]) if r.get("shipping_cost") is not None else None
    except (TypeError, ValueError):
        ship_cost = None
    has_req = bool(db.effective_requirements(search) or _advisor_prefs(search))
    req = r.get("req") if has_req and r.get("req") in ("ja", "nein", "unklar") else None
    note = str(r["req_note"])[:120] if req and r.get("req_note") else None
    if req == "nein" and relevant:
        relevant, reason = False, f"{db.REQ_FAILED} ({note or 'laut Inserat'})"
    db.update_hit_ai(search["id"], key, relevant, reason, condition, shipping, single, year, ship_cost, req, note,
                     set_items, estimated, size, weight)
    return True


def apply_platform_shipping(key: str, flag: str | None, rescore: bool = True) -> set[int]:
    """Versandangabe der Plattform übernehmen – gleich für alle Plattformen und alle Suchen mit dem Inserat.

    Bewertete Treffer bekommen sie sofort (Lieferweg, Endpreis); bei «Nur mit Versand» und «nein» fliegt der
    Treffer raus. Wurde er wegen «kein Versand» aussortiert und die Plattform sagt «ja», prüft die KI neu.
    Gibt die betroffenen Suchen zurück."""
    if flag not in ("ja", "nein") or not db.update_listing_shipping(key, flag):
        return set()
    changed = set()
    for hit in db.hits_of_listing(key):
        sid = hit["search_id"]
        if hit["ai_relevant"] is None:
            continue  # die KI-Auswertung übernimmt die Angabe (_store_facts)
        if flag == "ja" and hit["ai_reason"] == db.NO_SHIPPING:
            db.reset_hit_ai(sid, key)
        else:
            db.set_hit_shipping(sid, key, flag)
            if flag == "nein" and hit["ai_relevant"] == 1:
                if area.rejects_pickup(hit):
                    db.set_hit_relevant(sid, key, False, db.NO_SHIPPING)
                elif not hit.get("near_km"):
                    s = db.get_search(sid)
                    eff = db.effective_requirements(s) if s else ""
                    if eff and re.search(r"\b(versand|abholung|umkreis|km)\b", eff, re.I):
                        db.reset_hit_ai(sid, key)
        changed.add(sid)
    if rescore:
        for sid in changed:
            scoring.rescore_search(sid)
    return changed


def evaluate_listings(search_id: int) -> int:
    """Bewertet bis zu 20 offene Treffer einer Suche. Gibt die Zahl erledigter Treffer zurück (0 = fertig)."""
    cfg = get_config()
    api_key = cfg.get("ai", {}).get("gemini_api_key")
    search = db.get_search(search_id)
    if not api_key or not search:
        return 0

    hits = db.hits_for_search(search_id, limit=1000)
    open_hits = [h for h in hits if h.get("ai_relevant") is None and not h.get("gone_at")]

    # Günstige Vorprüfungen ohne Gemini
    feedback = db.manual_feedback_for_search(search_id, limit=30)
    favorites = db.favorites_for_search(search_id, limit=15)
    done = 0
    to_evaluate = []
    for h in open_hits:
        txt = f"{h.get('title','')} {h.get('description_full') or ''}".lower()
        if excluded(search.get("exclude_words") or [], h.get("title")):
            db.update_hit_ai(search_id, h["key"], False, "Ausgeschlossener Begriff")
            done += 1
        elif not matches_search(search, h.get("title", "")):
            # Treffer von vor dem Vorfilter (runner._filter)
            db.update_hit_ai(search_id, h["key"], False, "Suchwörter fehlen im Titel")
            done += 1
        elif (fb_reason := matches_negative_feedback(search, h.get("title"), feedback, favorites)):
            db.update_hit_ai(search_id, h["key"], False, fb_reason)
            done += 1
        elif area.rejects_pickup(search) and (h.get("ship_flag") == "nein" or (
                h.get("ship_flag") != "ja" and any(t in txt for t in _NO_SHIP))):
            db.update_hit_ai(search_id, h["key"], False, db.NO_SHIPPING)
            done += 1
        else:
            to_evaluate.append(h)
    to_evaluate = to_evaluate[:20]
    if not to_evaluate:
        if done:
            scoring.rescore_search(search_id)
        return done

    # Detailbeschreibungen nachladen – Ricardo nicht: sperrt bei Einzelabrufen schnell,
    # der Prüflauf lädt dort nur neue Treffer (runner.py)
    adapters = all_adapters(cfg)
    for h in to_evaluate:
        if h.get("description_full") or h["platform"] not in ("tutti", "anibis", "kleinanzeigen", "willhaben", "blocket"):
            continue
        try:
            time.sleep(random.uniform(1, 2))
            adapter = adapter_for_source(adapters, h["platform"])
            imp = "chrome_android" if h["platform"] == "kleinanzeigen" else "chrome"
            page = fetch_html(h["url"], adapter.platform_cfg().get("fetcher", "http"), impersonate=imp)
            st = status_from_page(page)
            if st == "gone":
                db.mark_listing_gone(h["key"])
                h["_gone"] = True
                continue
            if st == "reserved":
                db.set_listing_reserved(h["key"], True)
            desc = extract_description_from_page(page, h["platform"])
            if desc:
                db.update_listing_description(h["key"], desc)
                h["description_full"] = desc
            flag = shipping_from_page(page, h["platform"])
            apply_platform_shipping(h["key"], flag, rescore=False)
            if flag in ("ja", "nein"):
                h["ship_flag"] = flag
        except GoneError:
            db.mark_listing_gone(h["key"])
            h["_gone"] = True
        except Exception as exc:
            log.warning("Konnte Beschreibung für %s nicht laden: %s", h["url"], exc)

    remaining = []
    for h in to_evaluate:
        if h.get("_gone"):
            continue
        if area.rejects_pickup(search) and h.get("ship_flag") == "nein":
            db.update_hit_ai(search_id, h["key"], False, db.NO_SHIPPING)
            done += 1
            continue
        remaining.append(h)
    to_evaluate = remaining
    if not to_evaluate:
        if done:
            scoring.rescore_search(search_id)
        return done

    items = [{
        "key": h["key"],
        "title": h["title"],
        "price": price_text(h),
        "location": h.get("location"),
        "platform_shipping": h.get("ship_flag"),
        "platform_condition": h.get("platform_condition"),
        "description": (h.get("description_full") or "")[:1800],
        "seller_chat": (h.get("seller_chat") or "")[:1000],
    } for h in to_evaluate]
    models = MODELS_SMART if (db.effective_requirements(search) or _advisor_prefs(search)) else MODELS_FAST
    try:
        results = _gemini_json(_facts_prompt(search, items), FACTS_INSTRUCTION, api_key, models=models)
    except Exception as exc:
        log.error("KI-Auswertung fehlgeschlagen: %s", exc)
        return done
    for r in results if isinstance(results, list) else []:
        if isinstance(r, dict) and _store_facts(search, r):
            done += 1
    scoring.rescore_search(search_id)
    return done


VALUATION_BATCH = 30
VALUATION_INSTRUCTION = """Du bist ein präziser Gebrauchtmarkt-Gutachter für die Schweiz / DACH-Region (Jahr 2026).
Du schätzt den REALISTISCHEN fairen Gebrauchtmarktpreis in CHF im typischen Zustand «gut» – BLIND, also ohne den geforderten Preis des Verkäufers zu kennen!
Antworte AUSSCHLIESSLICH mit gültigem JSON (Array mit einem Objekt pro Inserat):
- key: (string) exakter Inserat-Key
- spec: (string) ganz knappe Ausstattungs-/Modell-Zusammenfassung (max. 55 Zeichen), z.B. "M1 Max · 64GB · 2TB · 2021" oder "2024 · SLS · Alu-Bar" oder "Pi 5 · 8GB + Gehäuse" oder "Vitra Original · Holz"
- fair_chf: (number) geschätzter fairer Gebrauchtpreis in CHF im Zustand «gut».

WICHTIGE BEWERTUNGSREGELN (gelten universell für alle Produktkategorien):
1. Technik/Computer/Elektronik: Chip-Generation & Leistungsstufe (z.B. Base vs. Pro vs. Max vs. Ultra), CPU/GPU-Kerne, RAM (16 vs. 32/64/128 GB), SSD (256GB vs. 512GB/1TB/2TB/4TB), Displaygrösse, Modelljahr bzw. Raspi-Modell (Pi 1/Zero/Pico vs. Pi 4/Pi 5 8GB) prägen den Marktwert massiv – gewichte echte Mehrleistung realistisch (M4 Max 64GB ist ein Vielfaches wert von einem M1 Pro 16GB!).
2. Sport/Outdoor/Kites: Modelljahr/Generation, Modelllinie (z.B. SLS/D/LAB vs. Standard), Material/Grösse/Breite machen grosse Wertunterschiede.
3. Möbel/Design/Sonstiges: Original-Hersteller (z.B. Vitra, Hans Wegner, FDB, echte Antiquität) vs. schlichte Gebrauchtmöbel, Material (Massivholz/Leder vs. Furnier/Kunststoff), Set-/Zubehörumfang.
4. Sets & Einzelpreise: Wenn `single_only: true`, schätze NUR das gesuchte Hauptprodukt ohne Set-Beigaben. Wenn `single_only: false` und `set_items` gesetzt ist, schätze den Wert des gesamten sinnvollen Pakets.
5. Fehlt eine technische Angabe (z.B. ob Base, Pro oder Max, oder RAM/SSD ungenannt): rechne konservativ mit der üblichen Basis-Konfiguration des jeweiligen Modells/Jahrgangs.
6. Keine Fantasiezahlen, keine Rundung auf 0: immer realistische Schweizer Gebrauchtmarktpreise Ende 2026 in CHF für Zustand «gut» (Zustands-Auf-/Abschläge rechnet das Programm selbst!)."""


def estimate_fair_values(search_id: int, batch_size: int = VALUATION_BATCH, keys: list[str] | None = None) -> int:
    """Schätzt für Treffer einer Suche den ausstattungsspezifischen fairen Gebrauchtpreis (blind, ohne Angebotspreis)."""
    cfg = get_config()
    api_key = cfg.get("ai", {}).get("gemini_api_key")
    search = db.get_search(search_id)
    if not api_key or not search:
        return 0
    copied = 0
    if keys is None:
        copied = db.copy_cached_valuations(search_id)
        todo = db.hits_needing_valuation(search_id, limit=batch_size)
    else:
        wanted = set(keys)
        todo = [h for h in db.hits_for_search(search_id, limit=5000)
                if h["key"] in wanted and h.get("ai_relevant") == 1 and not h.get("gone_at")]
    if not todo:
        if copied:
            scoring.rescore_search(search_id)
        return copied

    items = [{
        "key": h["key"],
        "title": h["title"],
        "description": (h.get("description_full") or "")[:500],
        "year": h.get("ai_year"),
        "set_items": h.get("ai_set_items"),
        "single_only": bool(h.get("single_price")),
    } for h in todo]
    ctx = {
        "suche": search.get("query"),
        "basis_neupreis_chf": search.get("new_price"),
        "suche_marktpreis_median_chf": round(search["market_price"]) if search.get("market_price") else None,
        "inserate": items,
    }
    prompt = json.dumps(ctx, ensure_ascii=False)
    try:
        results = _gemini_json(prompt, VALUATION_INSTRUCTION, api_key, models=MODELS_PRO, timeout=90)
    except Exception as exc:
        log.warning("Spec-Bewertung fehlgeschlagen (Suche %s): %s", search_id, exc)
        if copied:
            scoring.rescore_search(search_id)
        return copied

    by_key = {h["key"]: h for h in todo}
    done = 0
    for r in results if isinstance(results, list) else []:
        if not isinstance(r, dict):
            continue
        k = r.get("key")
        if k not in by_key:
            continue
        try:
            fair = float(r.get("fair_chf"))
        except (TypeError, ValueError):
            continue
        if not (1.0 <= fair <= 500_000.0):
            continue
        spec = str(r.get("spec") or "").strip()[:60] or None
        db.update_hit_valuation(search_id, k, round(fair, 2), spec)
        done += 1
    if done or copied:
        scoring.rescore_search(search_id)
    return done + copied

def price_text(h: dict) -> str:
    """Preis für die KI – bei Auktionen mit Gebot und Laufzeit, damit ein tiefes Startgebot nicht als Betrug gilt."""
    cur = h.get("currency") or ""
    if h.get("auction"):
        parts = [f"Auktion, aktuelles Gebot {h['bid_price']:g} {cur}".strip() if h.get("bid_price") else "Auktion"]
        if h.get("bids") is not None:
            parts.append(f"{h['bids']} Gebote")
        if h.get("price") and h.get("bid_price") and h["price"] != h["bid_price"]:
            parts.append(f"Sofortkauf {h['price']:g} {cur}".strip())
        if h.get("ends_at"):
            parts.append(f"endet {h['ends_at'][:10]}")
        return ", ".join(parts) + " – der Endpreis steht noch nicht fest"
    return f"{h['price']:g} {cur}".strip() if h.get("price") else "Preis offen"


# ---------- Bildanalyse (pro Suche, nur auf Auftrag) ----------

IMAGE_INSTRUCTION = """Du siehst die Fotos eines Inserats plus Titel, Beschreibung und Inserat-Fakten. Antworte AUSSCHLIESSLICH mit einem
gültigen JSON-Objekt mit den Feldern:
- visual_model: (string) zuerst rein optisch anhand von Bauform, Gestell/Material, Logos und Etiketten benennen, was auf den Fotos sichtbar ist (oder "nicht eindeutig erkennbar" bei Verpackung/OVP, Tasche, Screenshot oder Detailfoto)
- finding: (string) kurzes, präzises optisches Fazit (max. 14 Wörter): sichtbarer Zustand/Mängel, Stil/Material, Modell/Jahrgang oder Zubehör-Umfang
- relevant: (boolean) NUR false, wenn die Fotos zweifelsfrei einen klaren Widerspruch zum gesuchten Produkt zeigen – z.B. ein klar lesbares anderes Markenlogo, eine offensichtlich komplett andere Bauform/Produktart oder blosses Zubehör ohne Hauptprodukt. Im Zweifel IMMER true (insbesondere bei OVP/Verpackung, verpackter Ware/Tasche, Detailaufnahme, Screenshot, ungünstigem Winkel/Licht oder optisch kaum unterscheidbaren Generationen/Grössen wie MacBook M1 vs. M2, 14" vs. 16" oder Pi im Gehäuse) – bei blossem Verdacht relevant = true lassen und den Hinweis knapp in finding vermerken. (Hinweis: Ob die KI-Filterung/Nutzervorgaben erfüllt sind, gehört NUR in req – relevant bleibt true, solange es das gesuchte Produkt ist)
- year: (integer oder null) Modelljahr, nur wenn auf den Fotos oder im Text bestimmbar
- condition: einer von "neu", "neuwertig", "sehr gut", "gut", "gebraucht", "defekt" – nur wenn die Fotos den Zustand
  klar zeigen, sonst null
- req: nur wenn KI-Filterung (Nutzervorgaben) gesetzt ist: "ja" / "nein" (nach Fotos und Text klar erfüllt bzw. nicht erfüllt)
  oder "unklar"; sonst null
- req_note: (string oder null) ganz kurz die Angabe zu den Vorgaben (max. 120 Zeichen)
- reason: (string) ein kluges 1-Satz-Fazit zum Inserat inkl. Fotobefund
Erfinde nichts: was die Fotos nicht zeigen, bleibt null bzw. «nicht erkennbar»."""

IMAGE_BATCH = 8          # Inserate pro Durchgang, danach kurze Pause
MAX_IMAGE_BYTES = 4_000_000
_DETAIL_IMAGE_PLATFORMS = ("tutti", "anibis", "kleinanzeigen", "willhaben", "blocket")


def _visual_key(search: dict) -> str:
    eff = db.effective_requirements(search)
    prefs = _advisor_prefs(search)
    custom = (search.get("image_prompt") or "").strip()
    raw = f"{eff}|{prefs}|{custom}"
    return "v3:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _image_prompt(search: dict, h: dict) -> str:
    eff_req = db.effective_requirements(search)
    prefs = _advisor_prefs(search)
    custom = (search.get("image_prompt") or "").strip()
    prompt = (
        f"Ich suche: '{search['query']}'.\n"
        "Prüfe anhand der Fotos (Bauform, Gestell/Material, Logos, Etiketten), was abgebildet ist; "
        "setze relevant aber nur bei zweifelsfreiem Widerspruch auf false (im Zweifel drinlassen).\n"
    )
    if custom:
        prompt += f"Zusätzlicher Foto-Fokus: «{custom}»\n"
    if eff_req:
        prompt += f"KI-Filterung (Nutzervorgaben): «{eff_req}»\n"
    if prefs:
        prompt += f"Gelernte Präferenzen des Nutzers: «{prefs}»\n"
    return prompt + "Inserat:\n" + json.dumps({
        "title": h["title"],
        "price": f"{h['price']:g} {h.get('currency') or ''}".strip() if h.get("price") else "Preis offen",
        "location": h.get("location"),
        "platform_shipping": h.get("ship_flag"),
        "description": (h.get("description_full") or "")[:1200],
    }, ensure_ascii=False)


def _fetch_images(h: dict, adapters) -> list[tuple[str, bytes]]:
    """Bis 4 Fotos: die Galerie der Inseratseite, wo die Plattform Einzelabrufe zulässt, sonst das Vorschaubild gross."""
    urls = []
    if h["platform"] in _DETAIL_IMAGE_PLATFORMS:
        try:
            adapter = adapter_for_source(adapters, h["platform"])
            imp = "chrome_android" if h["platform"] == "kleinanzeigen" else "chrome"
            page = fetch_html(h["url"], adapter.platform_cfg().get("fetcher", "http"), impersonate=imp)
            st = status_from_page(page)
            if st == "gone":
                db.mark_listing_gone(h["key"])
                return []
            if st == "reserved":
                db.set_listing_reserved(h["key"], True)
            urls = listing_images(page, h["platform"], h["external_id"])
            apply_platform_shipping(h["key"], shipping_from_page(page, h["platform"]), rescore=False)
        except GoneError:
            db.mark_listing_gone(h["key"])
            return []
        except Exception as exc:
            log.info("Galerie von %s nicht geladen: %s", h["url"], exc)
    if not urls and h.get("image"):
        urls = [image_url(h["image"], large=True)]
    images = []
    for url in urls:
        try:
            r = httpx.get(url, timeout=20, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}, proxy=proxy())
            mime = r.headers.get("content-type", "").split(";")[0]
            if r.status_code == 200 and mime.startswith("image/") and len(r.content) <= MAX_IMAGE_BYTES:
                images.append((mime, r.content))
        except Exception as exc:
            log.info("Bild %s nicht geladen: %s", url, exc)
    return images


def _fetch_preview_image(h: dict) -> list[tuple[str, bytes]]:
    """Schnelles Vorschaubild für die automatische kombinierte Text+Foto-Prüfung."""
    if not h.get("image"):
        return []
    try:
        r = httpx.get(image_url(h["image"], large=True), timeout=15, follow_redirects=True,
                      headers={"User-Agent": "Mozilla/5.0"}, proxy=proxy())
        mime = r.headers.get("content-type", "").split(";")[0]
        if r.status_code == 200 and mime.startswith("image/") and len(r.content) <= MAX_IMAGE_BYTES:
            return [(mime, r.content)]
    except Exception as exc:
        log.info("Vorschaubild %s nicht geladen: %s", h.get("url"), exc)
    return []


def _store_image_result(search: dict, h: dict, r: dict, prompt: str) -> None:
    """Bildbefund über die Text-Bewertung legen: Jahrgang, Zustand und Anforderung können sich ändern,
    ein klar anderes Produkt fliegt raus, eine nur am Text gescheiterte Anforderung kann jetzt erfüllt sein."""
    visual_model = str(r.get("visual_model") or "").strip()[:100] or None
    finding = str(r.get("finding") or visual_model or "")[:120] or None
    has_req = bool(db.effective_requirements(search) or _advisor_prefs(search))
    req = r.get("req") if has_req and r.get("req") in ("ja", "nein") else h.get("ai_req")
    req_note = (str(r["req_note"])[:120] if has_req and r.get("req") in ("ja", "nein") and r.get("req_note")
                else h.get("ai_req_note"))
    old_reason = h.get("ai_reason") or ""
    relevant = h.get("ai_relevant") == 1 or (old_reason.startswith(db.REQ_FAILED) and req == "ja")
    reason = str(r.get("reason") or "")[:300] or old_reason
    if r.get("relevant") is False:
        detail = finding or reason or visual_model
        relevant, reason = False, f"Laut Fotos nicht das gesuchte Produkt – {detail}" if detail else "Laut Fotos nicht das gesuchte Produkt"
    elif req == "nein":
        relevant, reason = False, f"{db.REQ_FAILED} ({req_note or finding or 'laut Fotos'})"
    try:
        year = int(r["year"]) if r.get("year") else h.get("ai_year")
    except (TypeError, ValueError):
        year = h.get("ai_year")
    if year is not None and not 1980 <= year <= datetime.now().year + 1:
        year = h.get("ai_year")
    condition = r.get("condition") if r.get("condition") in CONDITIONS[:-1] else h.get("ai_condition")
    if relevant and (condition == "defekt" or scoring.is_defective({**h, "ai_condition": condition, "ai_reason": reason, "img_note": finding}, search)):
        relevant = False
        detail = finding or reason
        reason = f"{db.DEFECTIVE} – {detail}" if detail else db.DEFECTIVE
    db.set_hit_image_result(search["id"], h["key"], prompt, finding, relevant, reason, condition, year, req, req_note)


def _run_image_batch(search: dict, todo: list[dict], vkey: str, api_key: str, detail: bool) -> int:
    adapters = all_adapters(get_config()) if detail else []
    done = 0
    for h in todo:
        images = _fetch_images(h, adapters) if detail else _fetch_preview_image(h)
        if not images:  # nichts zu sehen: als geprüft markieren, sonst käme der Treffer immer wieder
            db.set_hit_image_result(search["id"], h["key"], vkey, "keine Fotos ladbar", h.get("ai_relevant") == 1,
                                    h.get("ai_reason"), h.get("ai_condition"), h.get("ai_year"), h.get("ai_req"),
                                    h.get("ai_req_note"))
            done += 1
            continue
        try:
            r = _gemini_json(_image_prompt(search, h), IMAGE_INSTRUCTION, api_key,
                             models=MODELS_SMART, images=images, timeout=120)
        except Exception as exc:
            log.error("Bildanalyse fehlgeschlagen: %s", exc)
            break  # Gemini nicht erreichbar: beim nächsten Durchgang weiter
        if isinstance(r, list):
            r = r[0] if r and isinstance(r[0], dict) else {}
        if isinstance(r, dict):
            _store_image_result(search, h, r, vkey)
            done += 1
        time.sleep(random.uniform(0.8, 1.5))
    if done:
        scoring.rescore_search(search["id"])
    return done


def analyze_images(search_id: int) -> int:
    """Wertet die Fotos von bis zu IMAGE_BATCH offenen Treffern aus (expliziter Foto-Auftrag)."""
    api_key = get_config().get("ai", {}).get("gemini_api_key")
    search = db.get_search(search_id)
    prompt = (search or {}).get("image_prompt", "").strip()
    if not api_key or not prompt:
        return 0
    todo = db.hits_for_image_check(search_id, prompt, limit=IMAGE_BATCH)
    return _run_image_batch(search, todo, prompt, api_key, detail=True)


def analyze_visual_auto(search_id: int, limit: int = 6) -> int:
    """Automatische kombinierte Text+Foto-Prüfung der neusten/besten Treffer (auch ohne separaten Foto-Auftrag)."""
    api_key = get_config().get("ai", {}).get("gemini_api_key")
    search = db.get_search(search_id)
    if not api_key or not search:
        return 0
    vkey = _visual_key(search)
    todo = db.hits_for_image_check(search_id, vkey, limit=limit)
    return _run_image_batch(search, todo, vkey, api_key, detail=False)


from collections import deque

AI_RUNNING = False
_active_evaluations: set[int] = set()
_eval_queue: deque[int] = deque()
_eval_worker_alive = False
_eval_lock = threading.Lock()
BG_STEP_DELAY_SEC = 4.0
BG_RETRY_DELAYS_SEC = (20.0, 45.0)


def _evaluate_search_pipeline(search_id: int) -> None:
    """Wertet EINE Suche seriell aus (verhindert 25 parallele Gemini-Threads & 429-Stürme nach Scans/Neustarts)."""
    retries = 0
    while True:
        processed = evaluate_listings(search_id)
        if processed > 0:
            retries = 0
            time.sleep(BG_STEP_DELAY_SEC)
            continue
        # processed == 0: Entweder alle offenen Treffer fertig ODER Gemini war kurzzeitig 429/503.
        if db.has_unevaluated_hits(search_id):
            if retries < len(BG_RETRY_DELAYS_SEC):
                wait_s = BG_RETRY_DELAYS_SEC[retries]
                retries += 1
                log.info("Suche %s hat noch offene Treffer (Gemini-Limit/Überlast) – Pause %.0fs (%d/%d)",
                         search_id, wait_s, retries, len(BG_RETRY_DELAYS_SEC))
                time.sleep(wait_s)
                continue
            log.warning("Hintergrund-Auswertung für Suche %s vertagt (Gemini nicht verfügbar)", search_id)
            return

        for _ in range(15):
            if not estimate_fair_values(search_id):
                break
            time.sleep(BG_STEP_DELAY_SEC)
        search = db.get_search(search_id) or {}
        if search.get("image_auto") and search.get("image_prompt"):
            while analyze_images(search_id):
                time.sleep(BG_STEP_DELAY_SEC)
        else:
            for _ in range(2):
                if not analyze_visual_auto(search_id, limit=6):
                    break
                time.sleep(BG_STEP_DELAY_SEC)
        log.info("Hintergrund-Auswertung für Suche %s beendet", search_id)
        notify_top_hits(search_id)
        from . import advisor, archive
        archive.snapshot(search_id)  # Langzeit-Archiv: Stand nach fertiger Bewertung
        if search.get("active", 1) and get_config().get("ai", {}).get("advisor_enabled"):
            advisor.maybe_run_daily_briefing_async(advisor.scope_key_for_search(search))
        return


def start_background_evaluation(search_id: int):
    global AI_RUNNING, _eval_worker_alive
    with _eval_lock:
        if search_id in _active_evaluations:
            return
        _active_evaluations.add(search_id)
        _eval_queue.append(search_id)
        AI_RUNNING = True
        if _eval_worker_alive:
            return
        _eval_worker_alive = True

    def _worker():
        global AI_RUNNING, _eval_worker_alive
        while True:
            with _eval_lock:
                if not _eval_queue:
                    _eval_worker_alive = False
                    AI_RUNNING = False
                    return
                sid = _eval_queue.popleft()
            log.info("Starte Hintergrund-Auswertung für Suche %s", sid)
            try:
                _evaluate_search_pipeline(sid)
            except Exception:
                log.exception("Hintergrund-Auswertung für Suche %s fehlgeschlagen", sid)
            finally:
                with _eval_lock:
                    _active_evaluations.discard(sid)
                    if not _eval_queue and not _active_evaluations:
                        AI_RUNNING = False

    threading.Thread(target=_worker, daemon=True, name="fund-ai-queue").start()


def suggest_alternatives(query: str) -> list[str]:
    """Erster Baustein des Suchprofils: wie nennen Verkäufer das Gesuchte im Titel, wenn nicht so wie im Suchtext?
    Höchstens zwei Begriffe (offizieller Produktname, gängige andere Schreibweise); leer, wenn der Suchtext schon der
    übliche Name ist. Nur ein Vorschlag im Formular («Vorschlagen»): an echten Suchen (Nov. 2026) lag die KI bei
    allgemeinen Begriffen oft daneben («thule urban glide 3» → «thule kinderwagen»), darum aktiviert sie nichts selbst."""
    api_key = get_config().get("ai", {}).get("gemini_api_key")
    if not api_key:
        return []
    prompt = f"""Gebrauchtsuche nach «{query}» auf Schweizer und deutschen Kleinanzeigen-Plattformen.
Frage: Unter welchem ANDEREN Namen bieten Verkäufer GENAU dieses Produkt an, sodass ein Inserat den Suchtext nicht
enthält? Typisch: der offizielle Produkt- oder Modellname, wenn der Suchtext ihn umschreibt (z.B. «Poäng
Schaukelstuhl» für «ikea schaukelstuhl»), oder eine gängige andere Schreibweise des Namens.
Regeln:
- Ist der Suchtext eine allgemeine Kategorie (z.B. «tisch», «sessel», «tisch biedermeier») und kein bestimmtes
  Produkt: leere Liste.
- Nennt der Suchtext den Produktnamen schon: leere Liste. Keine Untervarianten (Farben, Jahrgänge, Single/Doppel,
  Chip-Generationen), keine Oberbegriffe, keine ähnlichen Produkte anderer Marken, keine Schwesterprodukte derselben
  Serie (z.B. Sessel statt Schaukelstuhl).
- Zahlen aus dem Suchtext beibehalten. Höchstens 2 Begriffe mit 1–4 Wörtern. Im Zweifel leere Liste.
JSON: {{"alt": ["…"]}}"""
    try:
        data = _gemini_json(prompt, "Du kennst Produktnamen und wie sie in Kleinanzeigen heissen. Antworte nur mit JSON.",
                            api_key, timeout=30)
    except Exception as exc:
        log.info("Alternativ-Begriffe für «%s» nicht erzeugt: %s", query, exc)
        return []
    from .matching import clean_alts
    return clean_alts(query, (data or {}).get("alt") if isinstance(data, dict) else [])


def _call_gemini_text(prompt: str, system_instruction: str = "") -> str:
    cfg = get_config()
    api_key = cfg.get("ai", {}).get("gemini_api_key")
    if not api_key:
        return ""
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.3}
    }
    if system_instruction:
        payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}
    for model in _select_active_models(MODELS_SMART):
        url = f"{GEMINI_URL}/{model}:generateContent"
        try:
            for _ in range(2):
                resp = httpx.post(url, json=payload, headers=_gemini_headers(api_key), timeout=45)
                if resp.status_code != 503:
                    break
                time.sleep(2)
            resp.raise_for_status()
            with _cooldown_lock:
                _model_cooldown.pop(model, None)
            data = resp.json()
            return data["candidates"][0]["content"]["parts"][0]["text"].strip()
        except Exception as exc:
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
                with _cooldown_lock:
                    _model_cooldown[model] = time.monotonic() + _cooldown_for_429(exc.response)
            log.warning("Gemini Call (%s) fehlgeschlagen: %s", model, exc)
    return ""

def generate_seller_question(key: str, search_id: int) -> str:
    hits = db.hits_for_search(search_id, include_hidden=True, limit=5000)
    h = next((x for x in hits if x["key"] == key), None)
    if not h:
        return ""
    search = db.get_search(search_id) or {}
    req = (search.get("requirements") or "").strip()
    req_line = f"Meine Anforderungen: {req} (Stand laut KI: {h.get('ai_req') or 'offen'}, {h.get('ai_req_note') or '–'})\n" if req else ""
    prompt = f"""Gesuchtes Produkt: {search.get('query', '')}
{req_line}Inserat-Titel: {h.get('title', '')}
Preis: {h.get('price')} {h.get('currency')}
Beschreibung: {(h.get('description_full') or '')[:1000]}
Bisheriges KI-Fazit: {h.get('ai_reason') or ''}
Bisheriger Chat: {h.get('seller_chat') or ''}

Formuliere eine kurze, höfliche, direkte Nachricht an den Verkäufer (2-4 Sätze, ohne Platzhalter in eckigen Klammern), die die wichtigsten offenen Punkte klärt (z.B. unklare Anforderungen, Zustand/Mängel, Einzelkauf falls Set, Versand in die Schweiz bzw.
nach Jestetten (DE), Alter/Rechnung oder ein realistisches Preisangebot). Schreibe in der Sprache des Inserats."""
    draft = _call_gemini_text(prompt, "Du bist ein erfahrener Gebrauchtwaren-Käufer. Antworte nur mit dem direkten Nachrichtentext.")
    if draft:
        db.update_listing_draft(key, draft)
    return draft

def reevaluate_single_listing(key: str, search_id: int) -> bool:
    """Nach einer Verkäufer-Antwort: Fakten für dieses eine Inserat neu erheben."""
    api_key = get_config().get("ai", {}).get("gemini_api_key")
    search = db.get_search(search_id)
    h = next((x for x in db.hits_for_search(search_id, limit=1000) if x["key"] == key), None)
    if not api_key or not search or not h:
        return False
    item = {
        "key": key,
        "title": h["title"],
        "price": f"{h['price']:g} {h.get('currency') or ''}".strip() if h.get("price") else "Preis offen",
        "location": h.get("location"),
        "platform_shipping": h.get("ship_flag"),
        "description": (h.get("description_full") or "")[:1800],
        "seller_chat": (h.get("seller_chat") or "")[:1500],
    }
    prompt = _facts_prompt(search, [item]) + ("\nseller_chat ist die Antwort des Verkäufers oder eine Notiz von mir"
                                              " – beides hat Vorrang vor der Beschreibung.")
    try:
        results = _gemini_json(prompt, FACTS_INSTRUCTION, api_key)
    except Exception as exc:
        log.warning("Fehler bei Einzel-Neubewertung: %s", exc)
        return False
    r = results[0] if isinstance(results, list) and results else results
    if not isinstance(r, dict) or not _store_facts(search, {**r, "key": key}):
        return False
    estimate_fair_values(search_id, keys=[key])
    scoring.rescore_search(search_id)
    return True
