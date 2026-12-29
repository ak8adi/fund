"""Benachrichtigung via ntfy (App für iOS/Android/Mac, Server ntfy.sh oder selbst gehostet)."""

from __future__ import annotations

import logging
import re

import httpx

log = logging.getLogger(__name__)

TRUST_TAG = {"ok": "green_circle", "neutral": "white_circle", "check": "yellow_circle", "warn": "red_circle"}


def _publish(cfg: dict, payload: dict, force: bool = False) -> bool:
    n = cfg["ntfy"]
    if not n.get("topic") or not (n.get("enabled", True) or force):  # enabled: false = ntfy stillgelegt, Meldungen nur über die App
        return False
    headers = {"Authorization": f"Bearer {n['token']}"} if n.get("token") else {}
    try:
        resp = httpx.post(n["server"].rstrip("/"), json={"topic": n["topic"], **payload}, headers=headers, timeout=15)
        resp.raise_for_status()
        return True
    except httpx.HTTPError as exc:
        log.warning("ntfy fehlgeschlagen: %s", exc)
        return False


def format_price(price: float | None, currency: str) -> str:
    if price is None:
        return "Preis offen"
    if price == int(price):
        return f"{currency} {int(price):,}".replace(",", "'")
    return f"{currency} {price:,.2f}".replace(",", "'")


def image_url(url: str | None, large: bool = True) -> str | None:
    """Grössere Bildvariante der Plattform statt des kleinen Vorschaubilds (large: für Push, sonst für die Karte)."""
    if not url:
        return url
    if "c.tutti.ch/thumbnail/" in url or "c.anibis.ch/thumbnail/" in url:
        return url.replace("/thumbnail/", "/big/" if large else "/images/")
    if "img.kleinanzeigen.de" in url:
        return re.sub(r"rule=\$_\d+\.AUTO", "rule=$_59.AUTO", url)
    if "img.ricardostatic.ch" in url:
        # Bild-CDN (nicht ricardo.ch) liefert nur feste Grössen: t_265x200, t_1000x750, t_1800x1350
        return re.sub(r"/t_\d+x\d+/", "/t_1000x750/", url)
    if "cache.willhaben.at" in url and large:
        return url.replace("_hoved.jpg", ".jpg")
    if "i.ebayimg.com" in url:  # s-l225 → s-l500 (Karte) bzw. s-l1600
        return re.sub(r"/s-l\d+\.", "/s-l1600." if large else "/s-l500.", url)
    if "images.blocketcdn.se/dynamic/" in url:
        return re.sub(r"/dynamic/[^/]+/", "/dynamic/960w/" if large else "/dynamic/640w/", url)
    return url


def _amount(price: float | None, currency: str | None) -> str:
    """«135 CHF», «1'350 EUR» – wie auf der Website."""
    if price is None:
        return "Preis offen"
    return f"{price:,.0f} {currency or 'CHF'}".replace(",", "'")


TIER_PRIORITY = {"S": 5, "A": 4, "B": 3}
TIER_TAG = {"S": "star_struck", "A": "fire", "B": "+1"}

MIN_NEW_ADVANTAGE_PCT = 10.0      # analog zu views.WORTH_TIGHT: mindestens 10 % unter Neupreis
MIN_NEW_ADVANTAGE_CHF = 5.0
PRICE_DROP_MIN_PCT = 5.0
PRICE_DROP_MIN_CHF = 10.0
SMALL_PRICE_THRESHOLD_CHF = 100.0
SMALL_PRICE_DROP_MIN_PCT = 10.0
SMALL_PRICE_DROP_MIN_CHF = 5.0


def has_new_price_advantage(pay: float | None, new_total: float | None) -> bool:
    """True, wenn der Gebraucht-Endpreis mindestens 10 % unter dem verifizierten Neu-Endpreis liegt
    (oder kein Vergleichs-Neupreis vorhanden ist)."""
    if new_total is None or new_total <= 0:
        return True
    if pay is None or pay <= 0:
        return False
    saving = new_total - pay
    pct = saving / new_total * 100.0
    min_chf = min(MIN_NEW_ADVANTAGE_CHF, new_total * (MIN_NEW_ADVANTAGE_PCT / 100.0))
    return pct >= MIN_NEW_ADVANTAGE_PCT and saving >= min_chf


def is_significant_price_drop(prev_pay: float | None, cur_pay: float | None) -> bool:
    """True bei spürbarer Preissenkung gegenüber dem zuletzt gemeldeten Endpreis."""
    if not prev_pay or not cur_pay or cur_pay >= prev_pay:
        return False
    drop_chf = prev_pay - cur_pay
    drop_pct = drop_chf / prev_pay * 100.0
    if prev_pay < SMALL_PRICE_THRESHOLD_CHF:
        return drop_pct >= SMALL_PRICE_DROP_MIN_PCT and drop_chf >= SMALL_PRICE_DROP_MIN_CHF
    return drop_pct >= PRICE_DROP_MIN_PCT and drop_chf >= PRICE_DROP_MIN_CHF


def _hit_message(h: dict, search: dict, platform_labels: dict[str, str]) -> str:
    """Kurze, klare Push-Nachricht: Preis, Lieferung, Fakten der KI, Ort."""
    from . import fx as fx_rates
    from .config import get_config
    from .scoring import effective_price_chf

    lines = []
    price = _amount(h.get("single_price") or h["price"], h["currency"])
    if h.get("single_price") and h.get("price") and h["single_price"] < h["price"]:
        price = ("≈ " if h.get("single_estimated") else "") + price + f" (aus Setpreis {_amount(h['price'], h['currency'])})"
    chf = effective_price_chf(h, fx_rates.rates(get_config()))
    if search.get("new_price") and chf:
        price += f" · {chf / search['new_price'] * 100:.0f} % vom Neupreis"
    lines.append(f"💰 {price}")
    if drop := h.get("_price_drop"):
        lines.append(f"📉 Preis-Drop {_amount(drop[0], 'CHF')} → {_amount(drop[1], 'CHF')}")
    if h.get("delivery"):
        lines.append(f"📦 {h['delivery']}" + (f" → {_amount(round(h['total_chf']), 'CHF')} bis zu dir" if h.get("total_chf") else ""))
    facts = [x for x in (
        (h.get("ai_condition") or "").capitalize() if h.get("ai_condition") not in (None, "unbekannt") else "",
        str(h["ai_year"]) if h.get("ai_year") else "",
        h.get("ai_req_note") if h.get("ai_req") == "ja" else "",
    ) if x]
    if facts:
        lines.append("✅ " + " · ".join(facts))
    if h.get("ai_req") == "unklar":
        lines.append(f"❔ {h.get('ai_req_note') or 'Anforderung im Inserat nicht angegeben'}")
    if h.get("ai_reason"):
        lines.append(f"💬 {h['ai_reason'][:220]}")
    where = " · ".join(p for p in (platform_labels.get(h["platform"], h["platform"]), h.get("location")) if p)
    lines.append(f"📍 {where}")
    if h.get("trust_level") in ("check", "warn"):
        reasons = ", ".join(h.get("trust_reasons", [])[:2])
        lines.append(f"⚠️ {h.get('trust_label', '')}{': ' + reasons if reasons else ''}")
    if "Seriosität prüfen" in (h.get("score_reason") or ""):
        lines.append("⚠️ Sehr günstig – Seriosität prüfen")
    return "\n".join(lines)


def notify_hits(cfg: dict, search: dict, hits: list[dict], platform_labels: dict[str, str]) -> list[str]:
    """Schickt bis zu max_per_search Einzelmeldungen, sonst eine Sammelmeldung. Gibt gemeldete Keys zurück."""
    if not hits or not cfg["ntfy"].get("topic"):
        return []
    if not cfg["ntfy"].get("on_new", True) or not search.get("notify_new", 1):
        return []
    limit = int(cfg["ntfy"].get("max_per_search", 5))
    public = (cfg["web"].get("public_url") or "").rstrip("/")
    search_url = f"{public}/search/{search['id']}" if public else None
    sent: list[str] = []

    if len(hits) > limit:
        lines = [f"• {h.get('ai_tier') or '–'} · {_amount(h['price'], h['currency'])} – {h['title'][:55]}" for h in hits[:8]]
        if len(hits) > 8:
            lines.append(f"… und {len(hits) - 8} weitere")
        payload = {
            "title": f"{len(hits)} gute Angebote: {search['query']}",
            "message": "\n".join(lines),
            "tags": ["mag"],
        }
        if search_url:
            payload["click"] = search_url
        if _publish(cfg, payload):
            sent = [h["key"] for h in hits]
        return sent

    for h in hits:
        tier = h.get("ai_tier")
        head = f"{tier} · {h['ai_score']} Pkt · " if tier else ""
        payload = {
            "title": f"{head}{search['query']}"[:120],
            "message": f"{h['title'][:120]}\n" + _hit_message(h, search, platform_labels),
            "click": h["url"],
            "priority": TIER_PRIORITY.get(tier, 3),
            "tags": [TIER_TAG.get(tier, TRUST_TAG.get(h.get("trust_level"), "white_circle"))],
            "actions": [{"action": "view", "label": "Inserat öffnen", "url": h["url"], "clear": True}]
                       + ([{"action": "view", "label": "Alle Angebote", "url": search_url}] if search_url else []),
        }
        if h.get("image"):
            payload["attach"] = image_url(h["image"])
            payload["filename"] = "foto.jpg"
        if _publish(cfg, payload):
            sent.append(h["key"])
    return sent


def notify_top_hits(search_id: int) -> list[str]:
    """Strenge Top-3-Delta-Push-Regel: meldet nur Angebote, die
    (a) gegenüber dem verifizierten Neupreis einen echten Vorteil (>= 10 %) haben und
    (b) neu in die Top 3 der Suche aufsteigen oder innerhalb der Top 3 spürbar im Preis sinken."""
    from . import db
    from .adapters import all_adapters
    from .config import get_config
    from .trust import LEVELS

    cfg = get_config()
    search = db.get_search(search_id)
    if not search:
        return []
    from . import area, fx as fx_rates, scoring, views
    rates = fx_rates.rates(cfg)
    reference = search.get("market_price") or (search["new_price"] * scoring.USED_SHARE if search.get("new_price") else None)
    region = area.for_search(search)
    has_req = bool(db.effective_requirements(search))
    min_score = int(cfg["ntfy"].get("notify_min_score", 65))

    def _is_blocked(h: dict) -> bool:
        return bool(
            views.ko_reason(h, scoring.pay_price_chf(h, rates), reference, None, search, region)
            or scoring.is_defective(h, search)
            or scoring.unverified_description(h)
            or (has_req and h.get("ai_req") == "unklar")
        )

    v = views.build(search_id)
    new_total = (v["head"]["new"]["total"] if v["head"].get("new") else None) or search.get("new_price")
    top3 = [o for o in v["offers"] if not o["ko"] and not o.get("bidding") and not o.get("unverified")][:3]
    top3_keys = {o["key"] for o in top3}
    top3_pay = {o["key"]: float(o["pay"]) for o in top3}

    raw_hits = db.pending_top_hits(search_id, min_score)
    hits: list[dict] = []
    skipped_keys: list[str] = []
    pay_by_key: dict[str, float] = {}

    for h in raw_hits:
        pay = top3_pay.get(h["key"])
        if pay is None:
            pay = scoring.pay_price_chf(h, rates)
        if _is_blocked(h) or (top3_keys and h["key"] not in top3_keys) or not has_new_price_advantage(pay, new_total):
            skipped_keys.append(h["key"])
            continue
        if pay is not None:
            pay_by_key[h["key"]] = float(pay)
        hits.append(h)

    if skipped_keys:
        db.mark_notified(search_id, skipped_keys)

    # Preis-Drops innerhalb der aktuellen Top 3 für bereits früher gemeldete Inserate
    drop_candidates = sorted(top3_keys - {h["key"] for h in hits})
    if drop_candidates:
        for h in db.top_hits_for_price_drop(search_id, drop_candidates, min_score):
            cur_pay = top3_pay.get(h["key"]) or scoring.pay_price_chf(h, rates)
            if _is_blocked(h) or not has_new_price_advantage(cur_pay, new_total):
                continue
            prev_pay = float(h["notified_price"])
            if cur_pay is not None and is_significant_price_drop(prev_pay, float(cur_pay)):
                h["_price_drop"] = (round(prev_pay), round(float(cur_pay)))
                pay_by_key[h["key"]] = float(cur_pay)
                hits.append(h)

    for h in hits:
        h["trust_label"] = LEVELS.get(h.get("trust_level"), "")
    if not hits:
        return []
    if not cfg["ntfy"].get("on_new", True) or not search.get("notify_new", 1):
        db.mark_notified(search_id, [h["key"] for h in hits])  # Meldungen für neue Angebote ausgeschaltet
        return []
    add_app_notice(cfg, search, hits)  # die App holt ihre Meldungen selbst ab (/api/app/notices)
    if app_active() or not cfg["ntfy"].get("enabled", True) or not cfg["ntfy"].get("topic"):
        sent = [h["key"] for h in hits]  # ntfy wäre doppelt bzw. ist stillgelegt – die Meldung liegt für die App bereit
    else:
        sent = notify_hits(cfg, search, hits, {a.name: a.label for a in all_adapters(cfg)})
    db.mark_notified(search_id, sent, prices={k: pay_by_key[k] for k in sent if k in pay_by_key})
    return sent


def publish_urgent(cfg: dict, title: str, body: str, url: str) -> bool:
    """Dringende Meldung (Auktion endet gleich) über ntfy, höchste Priorität – nur wenn ntfy eingeschaltet ist."""
    return _publish(cfg, {"title": title[:200], "message": body, "click": url, "priority": 5, "tags": ["alarm_clock"]},
                    force=bool(cfg["ntfy"].get("auctions")))


APP_ACTIVE_DAYS = 7


def app_active() -> bool:
    """Hat die Android-App in den letzten Tagen nach Meldungen gefragt? Dann meldet sie, nicht ntfy."""
    from datetime import datetime, timedelta, timezone
    from . import db
    seen = db.kv_get("app_seen")
    return bool(seen) and datetime.now(timezone.utc) - datetime.fromisoformat(seen) < timedelta(days=APP_ACTIVE_DAYS)


def add_app_notice(cfg: dict, search: dict, hits: list[dict]) -> None:
    """Eine Sammelmeldung pro Suche und Auswertung für die App: die besten neuen Angebote mit Endpreis."""
    from . import db
    public = (cfg["web"].get("public_url") or "").rstrip("/")
    n = len(hits)
    title = f"{search['query']}: {n} neues Top-Angebot" if n == 1 else f"{search['query']}: {n} neue Top-Angebote"
    lines = []
    for h in hits[:3]:
        total = _amount(round(h["total_chf"]), "CHF") if h.get("total_chf") else _amount(h.get("price"), h.get("currency"))
        facts = " · ".join(x for x in ((h.get("ai_condition") or "") if h.get("ai_condition") != "unbekannt" else "",
                                        h.get("location") or "") if x)
        drop_tag = f" [Preis-Drop {_amount(h['_price_drop'][0], 'CHF')} → {_amount(h['_price_drop'][1], 'CHF')}]" if h.get("_price_drop") else ""
        lines.append(f"{total} – {h['title'][:60]}{drop_tag}" + (f" ({facts})" if facts else ""))
    if n > 3:
        lines.append(f"… und {n - 3} weitere")
    db.add_app_notice(search["id"], title, "\n".join(lines), f"{public}/search/{search['id']}" if public else None)


def send_test(cfg: dict) -> bool:
    return _publish(cfg, {"title": "fundus", "message": "Test – Benachrichtigungen funktionieren.", "tags": ["tada"]})


def send_weekly(cfg: dict, rows: list[dict]) -> bool:
    """Wochenübersicht: eine Zeile pro Suche."""
    if not rows:
        return False
    lines = [f"• {r['query']}: {r['week']} neu, {r['total']} gesamt" for r in rows]
    total = sum(r["week"] for r in rows)
    payload = {"title": f"Wochenübersicht: {total} neue Treffer", "message": "\n".join(lines), "tags": ["calendar"]}
    public = (cfg["web"].get("public_url") or "").rstrip("/")
    if public:
        payload["click"] = public
    return _publish(cfg, payload)
