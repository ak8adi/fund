"""Vertrauens-Check als Ampel – regelbasiert, ohne KI, mit kurzer Begründung.

Wichtig: Das ist ein Warnsignal-Detektor, keine Garantie. Wie aussagekräftig er ist,
hängt davon ab, wie viele Verkäuferdaten eine Plattform in der Trefferliste mitliefert
(eBay viel, Tutti/Anibis wenig).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .models import Listing

SUSPICIOUS = [
    (re.compile(r"whats\s?app|telegram", re.I), "Kontakt über WhatsApp/Telegram verlangt"),
    (re.compile(r"vorkasse|vorauskasse|vorauszahlung|western union|moneygram", re.I), "Vorauszahlung verlangt"),
    (re.compile(r"paypal\s*(freunde|friends|f&f)", re.I), "PayPal Freunde (kein Käuferschutz)"),
    (re.compile(r"nur\s+versand|kein\s+abholen|keine\s+abholung", re.I), "nur Versand, keine Abholung"),
    (re.compile(r"\b(replica|1:1|nachbau)\b", re.I), "möglicherweise Fälschung"),
]

LEVELS = {
    "ok": "Vertrauenswürdig",
    "neutral": "Keine Auffälligkeiten",
    "check": "Genauer anschauen",
    "warn": "Vorsicht",
}


@dataclass
class TrustResult:
    level: str
    reasons: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return LEVELS[self.level]


def buy_now(h: dict) -> float | None:
    """Sofortkauf-Preis einer Auktion, falls es einen gibt (liegt über dem aktuellen Gebot)."""
    if h.get("auction") and h.get("price") and h.get("bid_price") and h["price"] > h["bid_price"]:
        return h["price"]
    return None


_EXT_AUCTION_RE = re.compile(
    r"\b(via auktion|nätauktion|sälj(?:s|es) på auktion|auktioneras|auktionsavslut|"
    r"delta i budgivning\w*|aktuellt högsta bud|ps auction|vaxxa\.se|budi\.se|"
    r"klaravik\.se|auktiona\.se|kvd\.se|sajab\.se|tradera\.com|"
    r"auf auktion|wird versteigert|startgebot|mindestgebot)\b",
    re.I,
)


def is_external_auction(h: dict) -> bool:
    """Externe Auktions-Inserate (z.B. vaxxa.se / budi.se / PS Auction auf Blocket),
    deren Preis nur ein Start-/Zwischengebot und kein Festpreis ist."""
    blob = f"{h.get('title') or ''} {h.get('description_full') or ''}"
    return bool(blob.strip() and _EXT_AUCTION_RE.search(blob))


def is_auction(h: dict) -> bool:
    return bool(h.get("auction")) or is_external_auction(h)


def bidding(h: dict) -> bool:
    """Reine Auktion ohne Sofortkauf: der Preis steht erst am Ende fest. Das aktuelle Gebot ist kein Angebotspreis –
    solche Inserate zählen nicht für Marktpreis, «gebraucht ab» und Bestenliste, sondern stehen im Auktions-Bereich."""
    return (bool(h.get("auction")) and buy_now(h) is None) or (not h.get("auction") and is_external_auction(h))


def as_bid(h: dict) -> dict:
    """Das Inserat so, als wäre das aktuelle Gebot der Preis – für «was kostet es beim Gebot» und «lohnt sich bis»,
    auch wenn es daneben einen Sofortkauf gibt."""
    return {**h, "price": h.get("bid_price") or h.get("price"), "single_price": None}


def listing_price(h: dict) -> float | None:
    """Preis, mit dem fundus rechnet, in der Währung des Inserats: Einzelpreis aus einem Set; bei Auktionen mit
    Sofortkauf der Sofortpreis (zu dem ist es sicher zu haben); bei reinen Auktionen das aktuelle Gebot –
    das ist nur ein Zwischenstand, siehe bidding()."""
    if h.get("single_price"):
        return h["single_price"]
    if h.get("auction"):
        return buy_now(h) or h.get("bid_price") or h.get("price")
    return h.get("price")


def price_in_chf(price: float | None, currency: str, fx: dict) -> float | None:
    if price is None or price <= 0:
        return None
    return price * float(fx.get(currency, 1.0))


def assess(l: Listing) -> TrustResult:
    """Nur Verkäufer- und Textsignale. Der Preisvergleich mit dem Markt gehört zur Suche und steckt
    im Deal-Score (scoring.py) – früher verfälschten Zubehör und Fehltreffer hier den Median."""
    score = 0
    reasons: list[str] = []
    s = l.seller
    has_data = False

    if s.rating_count is not None or s.rating_pct is not None:
        has_data = True
        count = s.rating_count or 0
        pct = s.rating_pct
        text = f"{count} Bewertungen" + (f", {pct:.1f} % positiv" if pct is not None else "")
        if pct is not None and count >= 5 and pct < 90:
            score -= 2
            reasons.append(f"schwache Bewertungen ({text})")
        elif count >= 50 and (pct is None or pct >= 98):
            score += 2
            reasons.append(text)
        elif count >= 10 and (pct is None or pct >= 95):
            score += 1
            reasons.append(text)
        elif count < 3:
            score -= 1
            reasons.append("kaum Bewertungen")
        else:
            reasons.append(text)

    if s.member_since:
        has_data = True
        days = (datetime.now(timezone.utc) - s.member_since).days
        if days < 30:
            score -= 2
            reasons.append(f"Konto erst {max(days, 0)} Tage alt")
        elif days > 3 * 365:
            score += 1
            reasons.append(f"Mitglied seit {s.member_since.year}")

    if s.verified:
        has_data = True
        score += 1
        reasons.append("verifiziert")

    for pattern, text in SUSPICIOUS:
        if pattern.search(l.title):
            score -= 2
            reasons.append(text)

    if not l.image:
        score -= 1
        reasons.append("kein Foto")

    if score <= -2:
        level = "warn"
    elif score < 0:
        level = "check"
    elif score >= 1 and has_data:
        level = "ok"
    else:
        level = "neutral"
    return TrustResult(level, reasons)
