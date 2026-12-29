"""Deal-Score: wie gut ist ein Angebot im Vergleich zum aktuellen Markt?

Die KI liefert nur Fakten (relevant, Zustand, Jahrgang, Versand, Einzelpreis). Das Ranking rechnet dieses
Modul, damit Scores über Stapel und Zeit vergleichbar sind und ein neues, besseres Angebot
ältere automatisch nach unten schiebt. Verglichen wird der Endpreis (delivery.py) mit dem fairen Preis.

Score 50 = Endpreis entspricht dem fairen Preis (Marktpreis, angepasst an Zustand und Modelljahr).
Halber Preis → 90, ein Drittel → 100, doppelter Preis → 10.
"""

from __future__ import annotations

import math
import statistics
from datetime import datetime, timezone

import re

from . import db, fx as fx_rates
from .config import get_config
from . import delivery as deliv
from .matching import matches_search
from .trust import bidding, listing_price, price_in_chf

# Wert relativ zu neu; «gut» ist der typische Zustand im Gebrauchtmarkt
CONDITION_VALUE = {"neu": 1.0, "neuwertig": 0.95, "sehr gut": 0.9, "gut": 0.8, "gebraucht": 0.7, "defekt": 0.3}
TYPICAL = 0.8
MIN_PRICES = 3        # darunter kein Marktpreis
SCAM_RATIO = 0.35     # Preis unter 35 % des Marktpreises: typisches Betrugsmuster
TRUST_PENALTY = {"warn": 15, "check": 5}
YEARLY_LOSS = 0.10    # Wertverlust pro Modelljahr Unterschied zum mittleren Jahrgang
SLOPE = 40            # Punkte pro Verdoppelung des Preis-Leistungs-Verhältnisses
USED_SHARE = 0.6     # ohne Vergleichspreise: Marktpreis ≈ 60 % des Neupreises
AI_FAIR_MAX_MARKET_FACTOR = 1.45          # Standard-Variante: KI-Schätzwert max. 145 % vom Marktpreis
AI_FAIR_MAX_MARKET_UPGRADE_FACTOR = 2.00  # Upgrade-/Set-Variante: max. 200 % vom Marktpreis
AI_FAIR_MAX_NEW_UPGRADE_FACTOR = 1.50     # Upgrade-/Set-Variante: max. 150 % vom Basis-Neupreis (× Zustand)

_UPGRADE_VARIANT_RE = re.compile(
    r"\b(max|ultra|32\s*gb|48\s*gb|64\s*gb|96\s*gb|128\s*gb|1\s*tb|2\s*tb|4\s*tb|8\s*tb|bundle|komplett|set)\b",
    re.I,
)

_WANT_DEFECT_RE = re.compile(r"\b(defekt|bastler|ersatzteil|reparatur)", re.I)
_DEFECT_RE = re.compile(
    r"(?<!\bkein )(?<!\bkeine )(?<!\bkeinen )(?<!\bnicht )(?<!\bohne )(?<!\bnie )(?<!\bno )(?<!\bfrei von )"
    r"\b(defekt\w*|teildefekt\w*|kaputt\w*|bastler\w*|ersatzteil\w*|displaybruch|displayschaden|"
    r"bildschirmschaden|glasbruch|wasserschaden|flüssigkeitsschaden|aktivierungssperre|"
    r"icloud[- ]?sperre|mdm[- ]?(?:lock|sperre)|bios[- ]?passwort|non funzionante|per ricambi|"
    r"for parts|cracked screen|not working|funktioniert nicht|startet nicht|geht nicht an|"
    r"fuktskad\w*|vattenskad\w*|trasig\w*|defekt skärm|spricka i skärmen|"
    r"(?:bildschirm|display)(?:\s+ist)?\s+(?:defekt|kaputt|gebrochen|gerissen|schwarz)|"
    r"(?:tastatur|akku)(?:\s+ist)?\s+defekt|streifen im (?:display|bildschirm))\b",
    re.I,
)


def wants_defective(search: dict | None) -> bool:
    if not search:
        return False
    text = f"{search.get('query') or ''} {search.get('requirements') or ''}"
    return bool(_WANT_DEFECT_RE.search(text))


_PLACEHOLDER_PRICE_RE = re.compile(
    r"\b(platzhalter|symbolpreis|scheinpreis|preis\s+ist\s+platzhalter|preis\s+auf\s+anfrage)\b",
    re.I,
)


def is_placeholder_price(h: dict, reference: float | None = None) -> bool:
    """1-EUR/1-CHF-Platzhalterpreise (z.B. '1 € VB') oder von der KI erkannte Platzhalterpreise."""
    if _PLACEHOLDER_PRICE_RE.search(h.get("ai_reason") or ""):
        return True
    raw = listing_price(h)
    return raw is not None and raw <= 1.0 and reference is not None and reference >= 15


def is_defective(h: dict, search: dict | None = None) -> bool:
    """True, wenn das Inserat defekt/beschädigt ist (ausser der Nutzer sucht ausdrücklich danach)."""
    if wants_defective(search):
        return False
    if h.get("ai_condition") == "defekt" or h.get("platform_condition") == "defekt":
        return True
    blob = " ".join(
        str(h.get(k) or "")
        for k in ("title", "description_full", "seller_chat", "ai_reason", "img_note")
    )
    return bool(blob.strip() and _DEFECT_RE.search(blob))


def unverified_description(h: dict) -> bool:
    """Ricardo-Inserate ohne Beschreibung/Chat, deren Zustand oder Anforderungen nicht gesichert sind."""
    if h.get("platform") != "ricardo":
        return False
    if (h.get("description_full") or "").strip() or (h.get("seller_chat") or "").strip():
        return False
    return (
        (h.get("ai_condition") or "unbekannt") in ("", "unbekannt", "gebraucht")
        or h.get("ai_req") == "unklar"
    )


def effective_price_chf(h: dict, fx: dict) -> float | None:
    """Einzelpreis aus Set-Inseraten hat Vorrang vor dem Inseratpreis."""
    return price_in_chf(listing_price(h), h.get("currency") or "CHF", fx)


def pay_price_chf(h: dict, fx: dict) -> float | None:
    """Was du bezahlst: Endpreis inkl. Versand und Gebühren, sonst der Preis in CHF (Abholung, ohne Preisplan)."""
    return h.get("total_chf") or effective_price_chf(h, fx)


def _chf(amount: float) -> str:
    return f"{amount:,.0f}".replace(",", "'")


def tier_for(score: int) -> str:
    return "S" if score >= 80 else "A" if score >= 65 else "B" if score >= 45 else "C"


def _parse_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _is_unsold_expired_auction(h: dict) -> bool:
    return bool(h.get("ends_at") and h.get("gone_at") and h["gone_at"] == h["ends_at"] and h.get("auction") and not h.get("bids"))


def _market_weight(h: dict, now: datetime) -> float:
    """Gewicht gegen Survivorship-Bias: schnelle Abverkäufe (< 14 Tage) zählen doppelt,
    lange offene Ladenhüter (> 30 / > 60 Tage) werden im Marktpreis-Median stark abgewertet."""
    start_dt = _parse_ts(h.get("posted_at") or h.get("hit_seen") or h.get("first_seen"))
    gone_dt = _parse_ts(h.get("gone_at"))
    if start_dt is None and gone_dt is None:
        return 1.0
    if gone_dt is not None:
        if _is_unsold_expired_auction(h):
            return 0.5
        if start_dt is None:
            return 1.3
        duration_days = max(0.0, (gone_dt - start_dt).total_seconds() / 86400.0)
        if duration_days < 14.0:
            return 2.0
        if duration_days <= 30.0:
            return 1.3
        return 0.8
    age_days = max(0.0, (now - start_dt).total_seconds() / 86400.0)
    if age_days <= 14.0:
        return 1.0
    if age_days <= 30.0:
        return 0.75
    if age_days <= 60.0:
        return 0.35
    return 0.25


def _weighted_median(weighted_prices: list[tuple[float, float]]) -> float:
    ordered = sorted(weighted_prices, key=lambda pair: pair[0])
    total_w = sum(w for _, w in ordered)
    half = total_w / 2.0
    cum = 0.0
    for idx, (price, weight) in enumerate(ordered):
        cum += weight
        if cum > half:
            return price
        if abs(cum - half) <= 1e-12:
            if idx + 1 < len(ordered):
                return (price + ordered[idx + 1][0]) / 2.0
            return price
    return ordered[-1][0]


def is_upgrade_variant(h: dict) -> bool:
    """True bei nachvollziehbar höherwertigen Varianten (z.B. Max/Ultra, viel RAM/SSD, Set/Bundle)."""
    if h.get("ai_set_items"):
        return True
    blob = f"{h.get('ai_spec') or ''} {h.get('title') or ''}"
    return bool(blob.strip() and _UPGRADE_VARIANT_RE.search(blob))


def clamped_ai_fair(h: dict, market: float | None = None, new_price: float | None = None) -> float | None:
    """KI-Ausstattungswert (ai_fair_chf) mit harten Leitplanken gegen Ausreisser und Aushebeln der Neupreis-Kappung."""
    raw = h.get("ai_fair_chf")
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    upgrade = is_upgrade_variant(h)
    if market is not None and market > 0:
        cap_market = float(market) * (AI_FAIR_MAX_MARKET_UPGRADE_FACTOR if upgrade else AI_FAIR_MAX_MARKET_FACTOR)
        val = min(val, cap_market)
    if new_price is not None and new_price > 0:
        cap_new = float(new_price) * (AI_FAIR_MAX_NEW_UPGRADE_FACTOR if upgrade else 1.0) * TYPICAL
        val = min(val, cap_new)
    return val


def fair_value(h: dict, market: float | None, typical_year: float | None = None, new_price: float | None = None) -> float:
    """Fairer Preis dieses Angebots in CHF: leitplanken-begrenzter KI-Ausstattungswert (ai_fair_chf) oder Such-Marktpreis,
    angepasst an Zustand und Modelljahr."""
    cond = h.get("ai_condition") or "unbekannt"
    eff_ai_fair = clamped_ai_fair(h, market, new_price)
    if eff_ai_fair is not None:
        return eff_ai_fair * CONDITION_VALUE.get(cond, TYPICAL) / TYPICAL
    value = float(market or 0) * CONDITION_VALUE.get(cond, TYPICAL) / TYPICAL
    year = h.get("ai_year")
    if year and typical_year:
        value *= (1 - YEARLY_LOSS) ** max(-6, min(6, typical_year - year))
    elif typical_year:
        value *= 1 - YEARLY_LOSS  # ohne Jahrgang vorsichtig rechnen: ältere Modelle nennen ihn seltener
    if new_price:
        value = min(value, new_price * CONDITION_VALUE.get(cond, TYPICAL))  # gebraucht nie mehr wert als neu
    return value


def score_hit(h: dict, market: float, fx: dict, typical_year: float | None = None,
              delivery: dict | None = None, new_price: float | None = None,
              plan: deliv.Plan | None = None, market_estimated: bool = False,
              search: dict | None = None) -> tuple[int, str, float]:
    """(Score 0–100, Begründung, Endpreis CHF) für einen relevanten Treffer mit Preis."""
    price = effective_price_chf(h, fx)
    plan = plan or deliv.plan(h, fx, delivery or {})
    total = plan.total
    cond = h.get("ai_condition") or "unbekannt"
    year = h.get("ai_year")
    value = fair_value(h, market, typical_year, new_price)
    score = 50 + SLOPE * math.log2(value / total) - plan.penalty
    eff_ai_fair = clamped_ai_fair(h, market, new_price)
    has_ai_fair = eff_ai_fair is not None
    if has_ai_fair:
        diff = (1 - total / value) * 100
        spec = f" · {h['ai_spec']}" if h.get("ai_spec") else ""
        parts = [f"Endpreis {abs(diff):.0f} % {'unter' if diff >= 0 else 'über'} fairem Wert ({_chf(value)} CHF{spec})"]
    else:
        diff = (1 - total / market) * 100
        parts = [f"Endpreis {abs(diff):.0f} % {'unter' if diff >= 0 else 'über'} "
                 + (f"geschätztem Marktpreis ({_chf(market)} CHF, 60 % vom Neupreis)" if market_estimated
                    else f"Marktpreis ({_chf(market)} CHF)")]
    if new_price:
        upgrade = has_ai_fair and is_upgrade_variant(h)
        effective_new_cap = new_price * (AI_FAIR_MAX_NEW_UPGRADE_FACTOR if upgrade else 1.0)
        if price > effective_new_cap:
            score = min(score, 30)
            if upgrade:
                parts.append(f"über Varianten-Neupreisgrenze ({_chf(effective_new_cap)} CHF)")
            else:
                parts.append(f"teurer als neu ({_chf(new_price)} CHF)")
        elif not upgrade or price <= new_price:
            parts.append(f"{price / new_price * 100:.0f} % vom Neupreis")
    if cond != "unbekannt":
        parts.append(f"Zustand {cond}")
    if year:
        parts.append(f"Jahrgang {year}")
    if h.get("single_price"):
        parts.append("Einzelpreis aus Set geschätzt" if h.get("single_estimated") else "Einzelpreis aus Set")
    scam_ref = value if has_ai_fair else market
    if is_defective(h, search):
        score = 0
        parts.append("defekt – ausgeschlossen")
    elif is_placeholder_price(h, scam_ref):
        score = 0
        parts.append("Platzhalterpreis – ausgeschlossen")
    elif unverified_description(h):
        score = min(score, 59)
        parts.append("Beschreibung nicht prüfbar – Zustand/Mängel im Inserat prüfen")
    if scam_ref and total / scam_ref < SCAM_RATIO:  # extrem günstig: nicht mehr deckeln, aber sichtbar auf Prüfung hinweisen
        parts.append("sehr günstig – Seriosität prüfen")
    penalty = TRUST_PENALTY.get(h.get("trust_level"), 0)
    if penalty:
        score -= penalty
        parts.append("Verkäufer genauer anschauen")
    return max(0, min(100, round(score))), ", ".join(parts), total


def market_price(hits: list[dict], fx: dict, now: datetime | None = None) -> float | None:
    """Standzeit-/Abverkaufs-gewichteter Median der Angebotspreise relevanter Treffer.
    Schnell verschwundene Angebote (< 14 Tage) werden höher gewichtet, Ladenhüter (> 30 Tage offen) abgewertet.
    Geschätzte Set-Anteile und reine Auktionen zählen nicht mit."""
    ref_now = now or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    weighted: list[tuple[float, float]] = []
    for h in hits:
        if (h.get("ai_relevant") != 1 or h.get("_dup") or h.get("single_estimated")
                or bidding(h) or is_defective(h)):
            continue
        p = effective_price_chf(h, fx)
        if p and p > 0:
            weighted.append((p, _market_weight(h, ref_now)))
    return _weighted_median(weighted) if len(weighted) >= MIN_PRICES else None


def auction_limit(h: dict, plan: deliv.Plan, reference: float, fx: dict, typical_year: float | None = None,
                  new_price: float | None = None) -> tuple[float, float]:
    """Reine Auktion: (Wert für dich, höchstes lohnendes Gebot) in CHF. Bis zu diesem Gebot liegt der Endpreis
    (Gebot + Versand, Gebühren, Fahrt) nicht über dem fairen Wert nach Zustand und Jahrgang."""
    value = fair_value(h, reference, typical_year, new_price)
    extras = plan.total - (effective_price_chf(h, fx) or 0)
    return value, max(0.0, value - extras)


def out_of_range(h: dict, search: dict, fx: dict) -> str | None:
    """Liegt der Preis ausserhalb des Preisrahmens der Suche? Der Vorfilter prüft das nur beim ersten Fund –
    ändert sich der Rahmen oder der Preis, gilt er hier weiter. Bei reinen Auktionen sagt das Gebot nichts
    über den Mindestpreis (es steigt noch), nur die Obergrenze zählt."""
    price = effective_price_chf(h, fx)
    if price is None:
        return None
    lo, hi = search.get("min_price"), search.get("max_price")
    if hi is not None and price > hi:
        return f"Über deinem Höchstpreis ({_chf(hi)} CHF)"
    if lo is not None and price < lo and not bidding(h):
        return f"Unter deinem Mindestpreis ({_chf(lo)} CHF)"
    return None


def typical_year(hits: list[dict]) -> float | None:
    years = [h["ai_year"] for h in hits if h.get("ai_relevant") == 1 and h.get("ai_year")]
    return statistics.median(years) if len(years) >= MIN_PRICES else None


def mark_duplicates(hits: list[dict]) -> None:
    """Gleicher Titel und Preis = dasselbe Angebot (neu eingestellt oder auf mehreren Plattformen).
    Der zuletzt gefundene zählt, die anderen bekommen _dup und fliessen nicht in den Marktpreis ein."""
    seen: set[tuple] = set()
    for h in sorted(hits, key=lambda x: x.get("hit_seen") or "", reverse=True):
        if h.get("ai_relevant") != 1:
            continue
        sig = (" ".join(re.findall(r"\w+", (h.get("title") or "").lower())), h.get("price"))
        if sig in seen:
            h["_dup"] = True
        seen.add(sig)


def rescore_search(search_id: int) -> float | None:
    cfg = get_config()
    fx = fx_rates.rates(cfg)
    hits = db.relevant_hits_for_view(search_id, limit=5000)
    search = db.get_search(search_id) or {}
    for h in hits:  # Vorfilter gilt auch für Bestand: nach einer Regeländerung stünde sonst Altes weiter als passend da
        if h.get("ai_relevant") == 1 and h.get("ai_reason") != "Manuell eingeblendet":
            if not matches_search(search, h.get("title") or ""):
                db.set_hit_relevant(search_id, h["key"], False, "Suchwörter fehlen im Titel")
                h["ai_relevant"] = 0
            elif is_defective(h, search):
                db.set_hit_relevant(search_id, h["key"], False, db.DEFECTIVE)
                h["ai_relevant"] = 0
    mark_duplicates(hits)
    market = market_price(hits, fx)
    year = typical_year(hits)
    new_price = search.get("new_price")
    reference = market or (new_price * USED_SHARE if new_price else None)
    dcfg = cfg.get("delivery", {})
    rows = []
    for h in hits:
        if h.get("ai_relevant") != 1:
            rows.append((None, None, None, None, None, h["key"]))
            continue
        p = deliv.plan(h, fx, dcfg, search.get("product_size"), search.get("product_weight"))
        label = p.label if p else None
        if p and p.import_vat:  # nicht im Endpreis – nur ausgewiesen, was eine Verzollung kosten würde
            label += f" · Einfuhr-MWST {_chf(p.import_vat)} CHF separat"
        if h.get("_dup"):
            rows.append((None, None, "Doppelt inseriert – gleiches Angebot weiter oben", None, label, h["key"]))
        elif p is None:
            rows.append((None, None, "Preis offen", None, label, h["key"]))
        elif why := out_of_range(h, search, fx):
            rows.append((None, None, why, p.total, label, h["key"]))
        elif bidding(h):  # kein Score: der Preis steht erst am Ende fest (Auktions-Bereich, auctions.py)
            bid = f"aktuelles Gebot {_chf(effective_price_chf(h, fx))} CHF"
            if reference is None and not h.get("ai_fair_chf"):
                rows.append((None, None, f"Auktion – {bid}, der Endpreis steht noch nicht fest", p.total, label, h["key"]))
            else:
                value, limit = auction_limit(h, p, reference, fx, year, new_price)
                rows.append((None, None, f"Auktion – {bid}. Wert für dich ≈ {_chf(value)} CHF: lohnt sich bis "
                                         f"{_chf(limit)} CHF Gebot", p.total, label, h["key"]))
        elif reference is None and not h.get("ai_fair_chf"):
            rows.append((None, None, "Noch zu wenig Vergleichspreise für einen Marktpreis", p.total, label, h["key"]))
        else:
            score, reason, total = score_hit(h, reference or float(h["ai_fair_chf"]), fx, year, dcfg, new_price, p, market is None, search=search)
            rows.append((score, tier_for(score), reason, total, label, h["key"]))
    db.set_scores(search_id, market, rows, clear_non_relevant=True)
    if deliv.pending():  # neue Abholorte: Fahrzeiten nachschlagen, danach neu rechnen
        deliv.resolve_pending(dcfg, rescore_all)
    return market


def rescore_all() -> None:
    for s in db.list_searches():
        rescore_search(s["id"])
