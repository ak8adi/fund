"""Symbolische Monochrom-SVG-Icons für Gruppen und Einzelsuchen (Gemini-generiert + sicherer Cache)."""

from __future__ import annotations

import json
import logging
import re
import threading
import xml.etree.ElementTree as ET

from . import ai, db
from .config import get_config

log = logging.getLogger(__name__)

_ALLOWED_TAGS = {"svg", "g", "path", "circle", "rect", "line", "polyline", "polygon", "ellipse"}
_ALLOWED_ATTRS = {
    "d", "cx", "cy", "r", "rx", "ry", "x", "y", "x1", "y1", "x2", "y2",
    "width", "height", "points", "transform", "fill", "stroke",
    "stroke-width", "stroke-linecap", "stroke-linejoin", "opacity",
}
_inflight: set[str] = set()
_lock = threading.Lock()

# Saubere Fallback-Icons (24x24, Lucide-ähnlich), sofort verfügbar ohne Wartezeit
_PRESETS: list[tuple[tuple[str, ...], str]] = [
    (("macbook", "mac book", "laptop", "notebook"),
     '<path d="M4 6a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v9H4V6z"/><path d="M2 18h20"/>'),
    (("tisch", "esstisch", "biedermeier", "schreibtisch"),
     '<path d="M3 8h18"/><path d="M5 8v10"/><path d="M19 8v10"/><path d="M5 11h14"/>'),
    (("sessel", "schaukelstuhl", "stuhl", "poäng", "poang", "sofa"),
     '<path d="M7 12V6a2 2 0 0 1 2-2h6a2 2 0 0 1 2 2v6"/><path d="M5 12a2 2 0 0 0-2 2v2h18v-2a2 2 0 0 0-2-2H5z"/><path d="M6 16v4M18 16v4"/>'),
    (("kitebar", "trust bar", "sensor pro", "bar"),
     '<path d="M3 7h18"/><path d="M7 7v4l5 6 5-6V7"/><circle cx="12" cy="19" r="1.5"/>'),
    (("kite", "rebel", "duotone", "surf"),
     '<path d="M12 3L4 11l8 3 8-3-8-8z"/><path d="M12 14v7"/><path d="M9 18l3 3 3-3"/>'),
    (("raspberry", "platine", "arduino", "chip"),
     '<rect x="6" y="6" width="12" height="12" rx="2"/><rect x="9.5" y="9.5" width="5" height="5" rx="1"/><path d="M9 3v3M15 3v3M9 18v3M15 18v3M3 9h3M3 15h3M18 9h3M18 15h3"/>'),
    (("velo", "fahrrad", "bike", "e-bike"),
     '<circle cx="6.5" cy="16.5" r="3.5"/><circle cx="17.5" cy="16.5" r="3.5"/><path d="M6.5 16.5L11 9h4l2.5 7.5M11 9l-2 4h5"/>'),
    (("kamera", "objektiv", "sony", "fuji", "leica"),
     '<path d="M4 8h3l2-2h6l2 2h3a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2v-8a2 2 0 0 1 2-2z"/><circle cx="12" cy="13" r="3.5"/>'),
    (("uhr", "watch", "garmin"),
     '<circle cx="12" cy="12" r="5"/><path d="M9 3h6M9 21h6M12 10v2.5l1.5 1"/>'),
]

_DEFAULT_INNER = '<path d="M12 3l3.2 5.8L21 12l-5.8 3.2L12 21l-3.2-5.8L3 12l5.8-3.2z"/>'


def _wrap_svg(inner: str) -> str:
    return (
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        f"{inner}</svg>"
    )


def fallback_icon(label: str, queries: list[str] | None = None) -> str:
    hay = " ".join([label or ""] + (queries or [])).lower()
    for keys, inner in _PRESETS:
        if any(k in hay for k in keys):
            return _wrap_svg(inner)
    return _wrap_svg(_DEFAULT_INNER)


@__import__("functools").lru_cache(maxsize=256)   # dieselben ~15 Icons bei jedem Seitenaufruf
def sanitize_svg(raw: str | None) -> str | None:
    """Prüft ein SVG strikt auf erlaubte Geometrie-Tags und erzwingt Monochrom-Styling (24x24)."""
    if not raw or "<svg" not in raw.lower():
        return None
    m = re.search(r"<svg\b[^>]*>.*?</svg>", raw, flags=re.I | re.S)
    if not m:
        return None
    snippet = re.sub(r'\s+xmlns="[^"]*"', "", m.group(0))
    try:
        root = ET.fromstring(snippet)
    except ET.ParseError:
        return None

    def _clean(elem: ET.Element) -> ET.Element | None:
        tag = elem.tag.split("}")[-1].lower()
        if tag not in _ALLOWED_TAGS:
            return None
        out = ET.Element(tag)
        if tag != "svg":
            for k, v in elem.attrib.items():
                kl = k.lower()
                if kl not in _ALLOWED_ATTRS:
                    continue
                if kl in ("fill", "stroke") and v.lower() not in ("none", "currentcolor"):
                    continue
                if "javascript:" in v.lower() or "url(" in v.lower():
                    continue
                out.set(kl, v)
        for child in elem:
            c = _clean(child)
            if c is not None:
                out.append(c)
        return out

    cleaned = _clean(root)
    if cleaned is None or len(cleaned) == 0:
        return None
    cleaned.set("viewBox", "0 0 24 24")
    cleaned.set("fill", "none")
    cleaned.set("stroke", "currentColor")
    cleaned.set("stroke-width", "1.8")
    cleaned.set("stroke-linecap", "round")
    cleaned.set("stroke-linejoin", "round")
    cleaned.set("aria-hidden", "true")
    return ET.tostring(cleaned, encoding="unicode")


_mem: dict = {"key": None, "at": 0.0, "icons": {}}   # Icons im Speicher: die Übersicht fragt pro Aufruf ~15-mal
MEM_MAX_AGE = 30   # Sekunden – danach wieder aus der Datenbank (z.B. von einem anderen Prozess geändert)


def _load_cache(fresh: bool = False) -> dict[str, str]:
    import time
    key = str(db.db_path())
    if not fresh and _mem["key"] == key and time.monotonic() - _mem["at"] < MEM_MAX_AGE:
        return _mem["icons"]
    raw = db.kv_get("icons")
    data: dict = {}
    if raw:
        try:
            loaded = json.loads(raw)
            data = loaded if isinstance(loaded, dict) else {}
        except Exception:
            data = {}
    _mem.update(key=key, at=time.monotonic(), icons=data)
    return data


def _save_icon(key: str, svg: str) -> None:
    with _lock:
        cache = dict(_load_cache(fresh=True))
        cache[key] = svg
        db.kv_set("icons", json.dumps(cache, ensure_ascii=False))
        _mem.update(key=str(db.db_path()), at=__import__("time").monotonic(), icons=cache)


def generate_icon_ai(label: str, queries: list[str] | None = None) -> str | None:
    """Erstellt per Gemini ein minimalistisches, symbolisches 24x24-Monochrom-SVG-Icon."""
    api_key = (get_config().get("ai") or {}).get("gemini_api_key")
    if not api_key:
        return None
    extra = f" (enthält Suchen: {', '.join(queries)})" if queries else ""
    system = (
        "Du entwirfst minimalistische Monochrom-Objekt-Icons im Stil von Lucide / SF Symbols.\n"
        "Antworte AUSSCHLIESSLICH mit gültigem JSON: {\"svg\": \"<svg viewBox=\\\"0 0 24 24\\\">...</svg>\"}.\n"
        "Regeln für das SVG:\n"
        "- Zeichne NUR das gesuchte physische Objekt selbst als klare Silhouette/Linienzeichnung.\n"
        "- NIEMALS eine Lupe, kein Vergrösserungsglas, kein Kreis mit Griff, kein Text, kein Rahmen.\n"
        "- Ausschliesslich klare Linien (fill=\"none\", stroke=\"currentColor\", stroke-width=\"1.8\", "
        "stroke-linecap=\"round\", stroke-linejoin=\"round\").\n"
        "- 2 bis 7 einfache Geometrie-Elemente (path, circle, rect, line, polyline, polygon), sauber in 3..21 auf 24x24 zentriert."
    )
    prompt = f"Symbolisches Objekt-Icon für den Gegenstand: «{label}»{extra}. Beispiele: Tisch -> Tischplatte mit Beinen; MacBook -> aufgeklappter Laptop; Sessel -> Sessel von vorne/Seite; Kitebar -> Lenkerstange mit Leinen-V; Kite -> Kitesurf-Schirm-Bogen; Raspberry Pi -> Mikrochip-Platine mit Pins."
    try:
        data = ai._gemini_json(prompt, system, api_key, timeout=25)
        raw_svg = data.get("svg") if isinstance(data, dict) else None
        return sanitize_svg(raw_svg)
    except Exception as exc:
        log.info("KI-Icon für %s fehlgeschlagen: %s", label, exc)
        return None


def _queue_bg(key: str, label: str, queries: list[str] | None) -> None:
    if not (get_config().get("ai") or {}).get("gemini_api_key"):
        return
    with _lock:
        if key in _inflight:
            return
        _inflight.add(key)

    def _work():
        try:
            svg = generate_icon_ai(label, queries)
            if svg:
                _save_icon(key, svg)
        finally:
            with _lock:
                _inflight.discard(key)

    threading.Thread(target=_work, daemon=True).start()


def get_icon(key: str, label: str, queries: list[str] | None = None) -> str:
    """Liefert gespeichertes KI-Icon sofort; falls noch nicht vorhanden, Fallback + Hintergrund-Erzeugung."""
    cached = _load_cache().get(key)
    if cached:
        clean = sanitize_svg(cached)
        if clean:
            return clean
    _queue_bg(key, label, queries)
    return fallback_icon(label, queries)


def regenerate_icon(key: str, label: str, queries: list[str] | None = None) -> str:
    """Erzeugt ein neues KI-Icon synchron und speichert es im Cache."""
    svg = generate_icon_ai(label, queries) or fallback_icon(label, queries)
    _save_icon(key, svg)
    return svg
