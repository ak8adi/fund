"""Weboberfläche: FastAPI + Jinja + HTMX. Läuft lokal, ein Nutzer, kein Login."""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from .. import APP_RELEASE_NOTES, APP_VERSION_CODE, APP_VERSION_NAME, advisor, ai, area, db, icons, newprice, runner, scoring
from ..adapters import all_adapters, adapter_for_source
from ..adapters.base import BlockedError, GoneError, fetch_html
from ..adapters.extract import extract_description_from_page, shipping_from_page, status_from_page
from ..config import get_config, save_settings
from ..matching import clean_alts, excluded, matches_search
from .. import notify
from ..notify import format_price, image_url, send_test, send_weekly
from ..scheduler import apply_schedule, next_runs, start_scheduler
from ..trust import LEVELS, is_auction, bidding as is_bidding

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
state: dict = {"scheduler": None}


@asynccontextmanager
async def lifespan(app: FastAPI):
    from .. import views
    cfg = get_config()
    db.init_db()
    if db.close_stale_runs():
        log.info("Abgebrochenen Lauf geschlossen")
    runner.available_sources(cfg)
    scoring.rescore_all()
    state["scheduler"] = start_scheduler(cfg)
    views.warm_cache_async()
    if cfg.get("ai", {}).get("gemini_api_key"):
        for sid in db.searches_with_unevaluated_hits():  # z.B. nach abgebrochenem Lauf liegengeblieben
            ai.start_background_evaluation(sid)
    yield
    if state["scheduler"]:
        state["scheduler"].shutdown(wait=False)


app = FastAPI(title="Fund", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


class _Gzip(GZipMiddleware):
    """Seiten komprimiert ausliefern (die Übersicht hat ~190 KB HTML) – ausser der APK, die ist schon gepackt und
    der Updater der App braucht ihre Länge."""

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path") == "/app.apk":
            await self.app(scope, receive, send)
        else:
            await super().__call__(scope, receive, send)


app.add_middleware(_Gzip, minimum_size=1024)
_STATIC_V: dict[str, tuple[tuple[int, int], str]] = {}


def static_url(name: str) -> str:
    """Adresse einer Datei unter /static mit Kennung ihres Inhalts: so darf das Handy sie dauerhaft behalten (siehe
    fresh_pages) und holt nach einer Änderung trotzdem sofort die neue Fassung – keine Versionsnummern von Hand."""
    path = HERE / "static" / name
    try:
        st = path.stat()
    except OSError:
        return f"/static/{name}"
    key = (st.st_mtime_ns, st.st_size)
    hit = _STATIC_V.get(name)
    if not hit or hit[0] != key:
        hit = _STATIC_V[name] = (key, hashlib.sha256(path.read_bytes()).hexdigest()[:10])
    return f"/static/{name}?v={hit[1]}"


templates.env.globals["static_url"] = static_url
APP_MARKER = "FundusApp"   # steht im User-Agent der Android-App (android/), schaltet die App-Ansicht ein
APK_PATH = HERE.parent.parent / "android" / "fundus.apk"
_APK_HASH_CACHE: dict[tuple[str, int, int], str] = {}


def _get_apk_info() -> tuple[bool, int, str]:
    """Prüft, ob die gebaute APK existiert und liefert (available, size_bytes, sha256) mit Cache."""
    if not APK_PATH.is_file():
        return False, 0, ""
    st = APK_PATH.stat()
    key = (str(APK_PATH), st.st_mtime_ns, st.st_size)
    cached = _APK_HASH_CACHE.get(key)
    if cached is None:
        h = hashlib.sha256()
        with open(APK_PATH, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        cached = h.hexdigest()
        _APK_HASH_CACHE.clear()
        _APK_HASH_CACHE[key] = cached
    return True, int(st.st_size), cached


@app.middleware("http")
async def fresh_pages(request: Request, call_next):
    """Seiten nie aus dem Cache: in der App (WebView) sähe man sonst alte Angebote. Bilder/CSS dürfen gecacht werden."""
    resp = await call_next(request)
    if resp.headers.get("content-type", "").startswith("text/html"):
        resp.headers["Cache-Control"] = "no-cache"
    elif request.url.path.startswith("/static/") and resp.status_code == 200:
        # mit Inhaltskennung (static_url): für immer gültig; ohne: bei jedem Aufruf kurz nachfragen statt raten
        versioned = "v" in request.query_params
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable" if versioned else "no-cache"
    loc = resp.headers.get("location", "")
    if 300 <= resp.status_code < 400 and loc.startswith(("http://", "https://")):
        # Hinter dem https-Vorschalter sieht der Server nur http. Eigene Weiterleitungen (z.B. /settings/ → /settings)
        # deshalb ohne Schema und Host schicken, sonst verlässt die App https und öffnet den Browser.
        from urllib.parse import urlsplit, urlunsplit
        u = urlsplit(loc)
        if u.netloc.lower() == request.headers.get("host", "").lower():
            resp.headers["location"] = urlunsplit(("", "", u.path or "/", u.query, u.fragment))
    if request.method == "POST":   # nach Änderungen die Auswertungen im Hintergrund auffrischen (views.py)
        from .. import views
        views.refresh_async()
    return resp


# ---------- Jinja-Helfer ----------

def _tz() -> ZoneInfo:
    return ZoneInfo(get_config()["schedule"].get("timezone", "Europe/Zurich"))


def ago(value: str | datetime | None) -> str:
    if not value:
        return "–"
    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    secs = (datetime.now(timezone.utc) - dt).total_seconds()
    if secs < 0:
        return dt.astimezone(_tz()).strftime("%d.%m. %H:%M")
    if secs < 90:
        return "gerade eben"
    if secs < 3600:
        return f"vor {int(secs // 60)} min"
    if secs < 86400:
        return f"vor {int(secs // 3600)} h"
    if secs < 7 * 86400:
        return f"vor {int(secs // 86400)} T."
    return dt.astimezone(_tz()).strftime("%d.%m.%Y")


WEEKDAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]


def clock(value: datetime | None) -> str:
    if not value:
        return "–"
    local = value.astimezone(_tz())
    return f"{WEEKDAYS[local.weekday()]} {local:%d.%m. %H:%M}"


def left(value: str | datetime | None) -> str:
    """Restlaufzeit: «noch 3 h», «noch 2 T.», «endet heute 18:00»."""
    if not value:
        return ""
    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    secs = (dt - datetime.now(timezone.utc)).total_seconds()
    if secs <= 0:
        return "abgelaufen"
    if secs < 3600:
        return f"noch {max(1, int(secs // 60))} min"
    if secs < 86400:
        return f"noch {int(secs // 3600)} h"
    return f"noch {int(secs // 86400)} T."


templates.env.filters["ago"] = ago
templates.env.filters["left"] = left
templates.env.filters["clock"] = clock
templates.env.globals["price"] = format_price
templates.env.globals["trust_labels"] = LEVELS
templates.env.globals["is_auction"] = is_auction
templates.env.globals["is_bidding"] = is_bidding


def _labels() -> dict[str, str]:
    return {a.name: a.label for a in all_adapters(get_config())}


def _source_label(source: str | None, platform: str) -> str:
    if source and source.startswith("EBAY_"):
        return "eBay " + source.split("_", 1)[1]
    return _labels().get(platform, platform)


templates.env.globals["source_label"] = _source_label
templates.env.globals["area_places"] = lambda s: area.places_for_search(s, fallback=False)
templates.env.globals["preset_cities"] = area.DEFAULT_PRESET_CITIES


def _num(value: str | None) -> float | None:
    """Zahl aus einem Formularfeld; «1'200», «1200.-», «CHF 80» werden verstanden, Unlesbares ergibt None."""
    if value is None:
        return None
    cleaned = re.sub(r"[^\d.,]", "", value.replace("'", "")).replace(",", ".").rstrip(".")
    try:
        return float(cleaned) if cleaned else None
    except ValueError:
        return None


def _ctx(request: Request, **kw) -> dict:
    cfg = get_config()
    evaluated, total = db.get_ai_progress()
    apk_available, apk_size, apk_sha256 = _get_apk_info()
    all_searches = db.list_searches()
    groups = sorted({s["group_name"] for s in all_searches if s.get("group_name")})
    group_items = [
        {
            "name": g,
            "icon_svg": icons.get_icon(
                f"g:{g.lower()}",
                g,
                [s["query"] for s in all_searches if s.get("group_name") == g],
            ),
        }
        for g in groups
    ]

    from .. import ai

    return {
        "request": request,
        "running": runner.is_running(),
        "scan": runner.progress(),
        "ai_running": ai.AI_RUNNING,
        "next_runs": next_runs(state["scheduler"]),
        "ntfy_ok": bool(cfg["ntfy"].get("topic")),
        "adapters": [(a.name, a.label) for a in all_adapters(cfg)],
        "groups": groups,
        "group_items": group_items,
        "cfg": cfg,
        "ai_progress": {"evaluated": evaluated, "total": total},
        "app_version_code": APP_VERSION_CODE,
        "app_version_name": APP_VERSION_NAME,
        "app_release_notes": APP_RELEASE_NOTES,
        "apk_info": {"available": apk_available, "size_bytes": apk_size, "sha256": apk_sha256},
        "is_app": APP_MARKER in request.headers.get("user-agent", "") or request.cookies.get("fundus_app") == "1",
        **kw,
    }


# ---------- Fehlerseiten ----------

def _wants_page(request: Request) -> bool:
    p = request.url.path
    return "text/html" in request.headers.get("accept", "") and not p.startswith(("/api/", "/static/"))


@app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, exc: StarletteHTTPException):
    if exc.status_code in (404, 405) and _wants_page(request):
        return templates.TemplateResponse(request, "fehler.html", _ctx(
            request, msg="Diese Seite gibt es nicht."), status_code=exc.status_code)
    return await http_exception_handler(request, exc)


@app.exception_handler(RequestValidationError)
async def _validation_error(request: Request, exc: RequestValidationError):
    # Nur Seitenaufrufe (z.B. /search/abc); abgeschickte Formulare behalten die 422-Antwort.
    if request.method == "GET" and _wants_page(request):
        return templates.TemplateResponse(request, "fehler.html", _ctx(
            request, msg="Diese Seite gibt es nicht."), status_code=404)
    return await request_validation_exception_handler(request, exc)


# ---------- Seiten ----------

@app.post("/api/listing/{key}/edit_description")
def edit_listing_description(request: Request, key: str, description: str = Form("")):
    listing = db.get_listing(key)
    if not listing:
        return HTMLResponse("Nicht gefunden", status_code=404)

    db.update_listing_description(key, description)
    # Neue Beschreibung → Fakten in allen Suchen neu erheben
    db.reset_hit_ai(None, key)
    try:
        with db.connect() as c:
            for row in c.execute("SELECT search_id FROM hits WHERE listing_key = ?", (key,)).fetchall():
                ai.start_background_evaluation(row["search_id"])
    except Exception as e:
        log.error("Fehler beim Starten der KI-Neubewertung: %s", e)

    # Seite neu laden: der Treffer wird neu bewertet und rutscht an seinen neuen Platz
    return HTMLResponse("", headers={"HX-Refresh": "true"})


GO_FRESH_MINUTES = 10  # so frisch geprüft muss ein Inserat beim Klick nicht nochmals abgefragt werden


def _go_page(listing: dict, status: str) -> HTMLResponse:
    text = {"gone": "ist nicht mehr verfügbar – verkauft, gelöscht oder abgelaufen.",
            "reserved": "ist laut Plattform reserviert."}[status]
    from html import escape
    return HTMLResponse(f"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<script>try{{var t=localStorage.getItem('fundus-theme');if(t)document.documentElement.dataset.theme=t}}catch(e){{}}</script>
<link rel="stylesheet" href="{static_url('style.css')}"><title>Fund</title>
<main class="wrap" style="max-width:560px;margin:12vh auto;padding:0 16px">
<div class="card"><h2 style="margin-top:0">{escape(listing['title'])}</h2>
<p>Dieses Inserat {text}</p>
<p class="muted small">Fund hat es eben auf der Plattform geprüft und in der Suche markiert.</p>
<p><a class="btn" href="javascript:history.back()">Zurück</a>
<a class="btn small" style="margin-left:8px" href="{escape(listing['url'])}" rel="noopener">Trotzdem öffnen</a></p></div></main>""")


@app.get("/go/{key:path}")
def go(key: str):
    """Klick auf ein Angebot: kurz prüfen, ob es noch zu haben ist (eine Abfrage, wie der Browser sie ohnehin macht),
    dann weiterleiten. Ricardo nicht – dort keine Inseratseiten, das Laufzeitende steht schon in der Suche."""
    listing = db.get_listing(key)
    if not listing:
        return RedirectResponse("/", status_code=303)
    if listing.get("gone_at"):
        return _go_page(listing, "gone")
    fresh = listing.get("checked_at") and (datetime.now(timezone.utc) - datetime.fromisoformat(listing["checked_at"])).total_seconds() < GO_FRESH_MINUTES * 60
    paused = db.platform_states().get(listing["platform"], {}).get("blocked_until")
    paused = paused and datetime.fromisoformat(paused) > datetime.now(timezone.utc)
    status = "reserved" if listing.get("reserved") else "ok"
    if listing["platform"] != "ricardo" and not fresh and not paused:
        try:
            status = runner.check_listing(all_adapters(get_config()), listing)
        except Exception as exc:  # Sperre, Zeitüberschreitung …: lieber direkt öffnen als blockieren
            log.info("Klick-Prüfung für %s übersprungen: %s", key, exc)
    if status in ("gone", "reserved"):
        return _go_page(listing, status)
    return RedirectResponse(listing["url"], status_code=302)


@app.get("/api/listing/{key}/description")
def get_listing_description(key: str):
    listing = db.get_listing(key)
    if not listing:
        return HTMLResponse("Nicht gefunden", status_code=404)
    if listing.get("description_full"):
        return HTMLResponse(listing["description_full"])
    if listing["platform"] == "ricardo":  # Ricardo sperrt Einzelabrufe sofort (429) – und damit die ganze Suche
        return HTMLResponse("Ricardo-Beschreibungen lädt fundus nicht einzeln (Ricardo sperrt solche Abrufe). "
                            "Das Inserat zeigt sie – oben auf das Angebot tippen.")
    try:
        if listing["platform"] == "ebay":
            runner.check_listing(all_adapters(get_config()), listing)
            listing = db.get_listing(key)
            if listing.get("gone_at"):
                return HTMLResponse("Inserat nicht mehr verfügbar (verkauft oder beendet).")
            return HTMLResponse(listing.get("description_full") or "Keine Beschreibung hinterlegt.")
        adapter = adapter_for_source(all_adapters(get_config()), listing["platform"])
        if adapter:
            fetcher = adapter.platform_cfg().get("fetcher", "http") if hasattr(adapter, "platform_cfg") else "http"
            page = fetch_html(listing["url"], fetcher, impersonate=runner.STATUS_CLIENT.get(listing["platform"], "chrome"))
            st = status_from_page(page)
            if st == "gone":
                db.mark_listing_gone(key)
                return HTMLResponse("Inserat nicht mehr verfügbar (verkauft oder gelöscht).")
            if st == "reserved":
                db.set_listing_reserved(key, True)
            ai.apply_platform_shipping(key, shipping_from_page(page, listing["platform"]))
            desc = extract_description_from_page(page, listing["platform"])
            if desc:
                db.update_listing_description(key, desc)
                return HTMLResponse(desc)
    except GoneError:
        db.mark_listing_gone(key)
        return HTMLResponse("Inserat nicht mehr verfügbar (verkauft oder gelöscht).")
    except BlockedError as e:
        if listing["platform"] != "ebay":
            db.mark_platform_blocked(listing["platform"], e.retry_after)
        return HTMLResponse("Plattform lässt gerade keine Abfrage zu – fundus pausiert sie eine Weile.")
    except Exception as e:
        log.error("Fehler beim Laden der Beschreibung: %s", e)
    return HTMLResponse("Konnte Beschreibung nicht laden.")

@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    """Übersicht: runde KI-Icon-Leiste (Alle + Gruppen + Einzelsuchen) + fokussierte Liste."""
    from .. import views
    db.expire_ended_listings()
    searches = db.list_searches()  # eigene Reihenfolge (per Ziehen in der Übersicht)
    rows = views.build_all(searches)
    blocks = views.grouped(rows)
    gs_map = db.all_group_settings()
    for b in blocks:
        if b["name"]:
            key = f"g:{b['name'].lower()}"
            b["key"] = key
            b["icon_svg"] = icons.get_icon(key, b["name"], [s["query"] for s, _ in b["rows"]])
            b["requirements"] = (gs_map.get(b["name"].lower(), {}).get("requirements") or "")
        else:
            s0 = b["rows"][0][0]
            key = f"s:{s0['id']}"
            b["key"] = key
            b["icon_svg"] = icons.get_icon(key, s0["query"], [s0["query"]])
            b["requirements"] = (s0.get("requirements") or "")
        b["unseen"] = sum((s.get("unseen") or 0) for s, _ in b["rows"])
        b["advisor_scope"] = key
        b["advisor_memory"] = db.get_advisor_memory(key)
        b["advisor_messages"] = db.list_advisor_messages(key, limit=15)
    total_open = sum(v["counts"]["open"] for _, v in rows)
    total_unseen = sum(s.get("unseen") or 0 for s, _ in rows)
    return templates.TemplateResponse(request, "index.html", _ctx(
        request,
        rows=rows, blocks=blocks, folded=db.folded(),
        total_open=total_open, total_unseen=total_unseen,
        group_reqs={k: v.get("requirements", "") for k, v in gs_map.items()},
        runs=db.last_runs(1),
        health=_health(runner.available_sources(get_config())),
    ))


@app.get("/api/overview/offers/{sid}", response_class=HTMLResponse)
def overview_offers(request: Request, sid: int, limit: int = 3):
    """Lädt Top-Angebote einer Suche erst beim Tippen auf das Gruppen-/Such-Icon nach."""
    from .. import views
    s = db.get_search(sid)
    if not s:
        return HTMLResponse("")
    v = views.build(sid)
    return templates.TemplateResponse(request, "_ov_offers.html", _ctx(
        request, search=s, offers=v["offers"], limit=max(1, min(limit, 8)),
    ))


@app.post("/api/icons/regenerate")
async def api_regenerate_icon(request: Request):
    """Erstellt ein neues symbolisches KI-Icon für eine Gruppe oder Einzelsuche."""
    data = await request.json()
    key = str(data.get("key") or "").strip()[:80]
    label = str(data.get("label") or "").strip()[:80]
    queries = [str(q) for q in (data.get("queries") or []) if str(q).strip()]
    if not key or not label:
        return JSONResponse({"ok": False}, status_code=400)
    svg = icons.regenerate_icon(key, label, queries or None)
    return JSONResponse({"ok": True, "key": key, "svg": svg})


@app.post("/overview/mark-seen")
async def overview_mark_seen(request: Request):
    ids: list[int] = []
    try:
        body = await request.json()
        if isinstance(body, dict) and isinstance(body.get("ids"), list):
            ids = [int(i) for i in body["ids"] if str(i).isdigit()]
    except Exception:
        ids = []
    if ids:
        db.mark_seen_many(ids)
    else:
        db.mark_all_seen()
    if ("application/json" in request.headers.get("accept", "")
            or "application/json" in request.headers.get("content-type", "")
            or request.headers.get("x-requested-with")):
        return JSONResponse({"ok": True, "ids": ids})
    return RedirectResponse("/", status_code=303)


APP_CHECK_AFTER_RUN = 45   # Minuten nach Scan-Beginn: dann sind Suche und KI-Auswertung meist fertig


@app.get("/api/app/notices")
def app_notices(after: int = -1):
    """Für die Android-App: neue Meldungen seit `after`, ob Scan/Auswertung noch laufen und wann sie wieder fragen soll.
    after=-1 (erster Kontakt): keine alten Meldungen nachliefern, nur den Stand zurückgeben."""
    from fastapi.responses import JSONResponse
    db.kv_set("app_seen", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    from .. import auctions
    busy = _busy()
    notices = [] if after < 0 or busy else db.app_notices_after(after, limit=100)
    last = notices[-1]["id"] if notices else (db.last_app_notice_id() if after < 0 else after)
    public = (get_config()["web"].get("public_url") or "").rstrip("/")
    digest = _digest(notices, public)
    # Dringend (Auktion endet gleich): sofort, einzeln und auch während eines Scans – jede genau einmal
    urgent = [{"id": n["id"], "title": n["title"], "body": n["body"], "url": n["url"] or f"{public}/", "urgent": True}
              for n in db.take_urgent_notices()]
    jitter = int(get_config()["schedule"].get("jitter_minutes", 0))
    upcoming = next_runs(state["scheduler"])
    nxt = (upcoming[0] + timedelta(minutes=jitter + APP_CHECK_AFTER_RUN)) if upcoming else \
        datetime.now(timezone.utc) + timedelta(hours=12)
    # Endet vorher eine Auktion, soll die App gleich nach deren Prüfung fragen (Job-Takt + 1 Min. Reserve)
    alert = auctions.next_alert_time()
    check = alert + timedelta(minutes=auctions.CHECK_EVERY_MIN + 1) if alert else None
    if check:
        nxt = min(nxt, check)
    iso = lambda t: t.astimezone(timezone.utc).isoformat(timespec="seconds")
    # auction_check: dieser Zeitpunkt ist zeitkritisch – die App stellt dafür einen exakten Wecker und versucht es
    # bei einem Fehlschlag rasch nochmals (ab App 1.4)
    return JSONResponse({"busy": busy, "last_id": last, "next_check": iso(nxt), "auction_check": iso(check) if check else None,
                         "notices": urgent + ([digest] if digest else [])})


AI_SETTLE_HOURS = 2   # so lange nach einem Scan auf ausstehende KI-Bewertungen warten


def _busy() -> bool:
    """Läuft noch ein Scan oder die KI – oder warten nach dem letzten Scan noch Angebote auf die KI?
    (Die App meldet erst, wenn wirklich alles fertig ist; fällt Gemini aus, höchstens AI_SETTLE_HOURS warten.)"""
    if runner.is_running() or ai.AI_RUNNING:
        return True
    runs = db.last_runs(1)
    if not runs or not runs[0].get("finished_at") or not get_config().get("ai", {}).get("gemini_api_key"):
        return False
    if datetime.now(timezone.utc) - datetime.fromisoformat(runs[0]["finished_at"]) > timedelta(hours=AI_SETTLE_HOURS):
        return False
    evaluated, total = db.get_ai_progress()
    return evaluated < total


def _digest(notices: list[dict], public: str) -> dict | None:
    """Eine Meldung pro Durchgang: alle Suchen mit neuen Top-Angeboten zusammengefasst."""
    if not notices:
        return None
    if len(notices) == 1:
        n = notices[0]
        return {"id": n["id"], "title": n["title"], "body": n["body"], "url": n["url"] or f"{public}/"}
    by_search: dict = {}
    for n in notices:  # pro Suche nur die neueste Sammelmeldung
        by_search[n["search_id"]] = n
    lines = [f"{n['title']} · {n['body'].splitlines()[0]}" for n in by_search.values()]
    return {"id": notices[-1]["id"], "url": f"{public}/",
            "title": f"Fund: neue Top-Angebote in {len(by_search)} Suchen", "body": "\n".join(lines)}


@app.get("/api/health")
def api_health():
    """Systemstatus für App- und Monitoring-Prüfungen (analog zu Pot)."""
    with db.connect() as c:
        c.execute("SELECT 1").fetchone()
    return JSONResponse(
        {
            "status": "ok",
            "version": APP_VERSION_NAME,
            "db": "ok",
            "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/app-version")
def api_app_version():
    """Aktuelle Android-App-Version & APK-Prüfsumme für den In-App-Updater."""
    available, size_bytes, sha256 = _get_apk_info()
    return JSONResponse(
        {
            "version_code": APP_VERSION_CODE,
            "version_name": APP_VERSION_NAME,
            "apk_available": available,
            "apk_url": "/app.apk",
            "size_bytes": size_bytes,
            "sha256": sha256,
            "release_notes": APP_RELEASE_NOTES,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get("/app.apk")
def app_apk():
    """Android-App zum Installieren übers Tailnet (android/build-android.sh legt sie hier ab)."""
    if not APK_PATH.is_file():
        return HTMLResponse("Noch keine App gebaut – auf dem Mac android/build-android.sh ausführen.", status_code=404)
    return FileResponse(
        APK_PATH,
        media_type="application/vnd.android.package-archive",
        filename="fundus.apk",
        headers={"Cache-Control": "no-store"},
    )


def _health(sources: list[dict]) -> list[dict]:
    """Plattform-Ampel für die Startseite: ok (liefert), zero (0 Treffer), bad (Fehler/Sperre), off."""
    out, seen = [], set()
    for s in sources:
        if not s["ready"]:  # z.B. eBay ohne Schlüssel: einmal pro Plattform statt pro Marktplatz
            if s["adapter"] not in seen:
                seen.add(s["adapter"])
                out.append({"label": s["label"].split(" ")[0], "state": "off", "short": "", "info": s["hint"]})
            continue
        err, count = s["last_error"], s["last_count"]
        if not s["enabled"]:
            st, short, info = "off", "aus", "ausgeschaltet"
        elif err:
            st, short, info = "bad", "pausiert" if err.startswith("Pausiert") else "Fehler", err
        elif not s["last_run"]:
            st, short, info = "off", "", "noch nicht abgefragt"
        else:
            st, short = ("ok", str(count)) if count else ("zero", "0")
            info = f"{count or 0} Treffer im letzten Lauf · {ago(s['last_run'])}"
            if s.get("last_partial"):   # einzelne Abfrage gestört, Plattform liefert: kein Hinweis auf der Übersicht
                info += f" · {s['last_partial']}"
        out.append({"label": s["label"], "state": st, "short": short, "info": info})
    return out


@app.post("/searches")
def create_search(
    query: str = Form(...),
    exclude: str = Form(""),
    min_price: str = Form(""),
    max_price: str = Form(""),
    platforms: list[str] = Form([]),
    allow_sets: str | None = Form(None),
    require_shipping: str | None = Form(None),
    requirements: str = Form(""),
    new_price: str = Form(""),
    near: str | None = Form(None),
    near_km: str = Form(""),
    near_place: str = Form(""),
    route_to: str = Form(""),
    route_km: str = Form(""),
    group_name: str = Form(""),
    alt_queries: str = Form(""),
):
    sid = db.save_search({
        "query": query, "exclude": exclude, "min_price": _num(min_price),
        "max_price": _num(max_price), "platforms": platforms or None,
        "allow_sets": True, "require_shipping": bool(require_shipping),
        "requirements": requirements, "group_name": group_name, **_area_fields(near, near_km, near_place, route_to, route_km),
    })
    if _num(new_price):
        db.set_new_price(sid, _num(new_price), "von Hand", True)
    if alt_queries.strip():
        db.set_alt_queries(sid, clean_alts(query, _split_alts(alt_queries)))
    runner.run_in_background("neue Suche", [sid])  # Bestand sofort einlesen (ohne Meldungen), sucht auch den Neupreis
    return RedirectResponse(f"/search/{sid}", status_code=303)


def _split_alts(text: str | None) -> list[str]:
    """Formularfeld «Auch suchen nach»: kommagetrennt oder eine pro Zeile."""
    return [a.strip() for a in (text or "").replace("\n", ",").split(",") if a.strip()]


def _area_fields(near, near_km: str, near_place: str, route_to: str, route_km: str) -> dict:
    """Formularfelder «In der Nähe»: nur gespeichert, wenn der Haken gesetzt ist. Orte werden gleich nachgeschlagen."""
    if not near:
        return {"near_km": None, "near_place": None, "route_to": None, "route_km": None}
    places = area.parse_places(near_place, route_to)
    fields = {"near_km": _num(near_km) or 30, "near_place": ", ".join(places) if places else None,
              "route_to": None, "route_km": _num(route_km) or None}
    try:
        area.for_search(fields)  # Orte und Verbindungsstrecken einmal nachschlagen (danach aus dem Cache)
    except Exception as exc:
        log.warning("Gebiet nicht bestimmbar: %s", exc)
    return fields


def _mark_filtered(hits: list[dict], search: dict) -> None:
    """Für die Liste: ausgeschaltete Plattform bzw. ausserhalb des Gebiets («nur in der Nähe») → unter «Ausgefiltert»."""
    from .. import area
    region = area.for_search(search)
    for h in hits:
        if search.get("platforms") and h["platform"] not in search["platforms"]:
            h["_inactive_platform"] = True
        elif region and h.get("ai_relevant") != 0 and (why := area.verdict(search, region, h)):
            h["_outside"] = why


def _sort_hits(hits: list[dict], search: dict) -> None:
    """Deal-Score (Standard) oder stur nach Endpreis in CHF, günstigster zuerst; Inserate ohne Preis ans Ende.
    Noch nicht von der KI geprüfte Inserate kommen nach den geprüften – sonst stünde neues Zubehör für
    ein paar Franken bis zur Prüfung zuoberst."""
    if search.get("sort_by") == "price":
        fx = fx_rates.rates(get_config())
        def chf(h):
            p = scoring.pay_price_chf(h, fx)  # Endpreis «bis zu dir», wie auf der Karte
            return (p is None, p or 0)
        hits.sort(key=lambda x: (bool(x.get("gone_at")), x.get("ai_relevant") is None, *chf(x)))
    else:
        hits.sort(key=lambda x: (bool(x.get("gone_at")), x.get("ai_score") is None, -(x.get("ai_score") or 0)))


@app.get("/search/{sid}", response_class=HTMLResponse)
def show_search(request: Request, sid: int):
    search = db.get_search(sid)
    if not search:
        return RedirectResponse("/", status_code=303)
    db.expire_ended_listings()  # abgelaufene Ricardo-/eBay-Inserate sofort als weg zeigen
    watching = runner.watch_in_background(sid)  # Angebote oben, die länger als 30 Min. ungeprüft sind
    img_done, img_total = db.image_progress(sid, search["image_prompt"]) if search.get("image_prompt") else (0, 0)
    from .. import views
    v = views.build(sid)
    total_hits, _ = db.hit_counts(sid)
    n_match = v["counts"]["open"]
    manual_fb_count = len(db.manual_feedback_for_search(sid, limit=100))
    scope = advisor.scope_key_for_search(search)
    gs = db.get_group_settings(search.get("group_name"))
    resp = templates.TemplateResponse(request, "search.html", _ctx(
        request, search=search, views=v, views_json=views.slim_for_search(v),
        total_hits=total_hits, n_match=n_match, manual_fb_count=manual_fb_count,
        effective_req=db.effective_requirements(search),
        group_req=(gs.get("requirements") if gs else ""),
        advisor_scope=scope,
        advisor_memory=db.get_advisor_memory(scope),
        advisor_messages=db.list_advisor_messages(scope, limit=20),
        watching=watching, img_progress={"done": img_done, "total": img_total},
    ))
    if db.mark_seen(sid):  # nach dem Rendern: «neu»-Markierung ist jetzt angeschaut
        views.refresh_async()  # … und die Übersicht findet beim Zurückgehen schon die neue Auswertung
    return resp

@app.get("/search/{sid}/fresh")
def search_fresh(sid: int):
    """Für die Suchseite: läuft die Verfügbarkeitsprüfung noch, und welche Angebote stehen jetzt oben?"""
    from fastapi.responses import JSONResponse
    from .. import views
    top = views.top_keys(views.build(sid)["offers"])
    return JSONResponse({"watching": runner.is_watching(sid), "top": top})


@app.get("/search/{sid}/part/{which}", response_class=HTMLResponse)
def search_part(request: Request, sid: int, which: str):
    """Selten gebrauchte Teile der Liste erst beim Aufklappen laden («Nicht mehr verfügbar», «Ausgefiltert») –
    grosse Suchen hätten sonst Seiten von mehreren MB."""
    search = db.get_search(sid)
    if not search or which not in ("gone", "filtered"):
        return HTMLResponse("")
    hits = db.hits_for_search(sid)
    _mark_filtered(hits, search)
    _sort_hits(hits, search)
    if which == "gone":
        hits = [h for h in hits if h.get("gone_at")]
    else:
        hits = [h for h in hits if not h.get("gone_at") and (h.get("_inactive_platform") or h.get("_outside")
                                                              or h.get("ai_relevant") == 0)]
    return templates.TemplateResponse(request, "_hit_list.html", _ctx(request, search=search, hits=hits))


@app.get("/search/{sid}/results", response_class=HTMLResponse)

def search_results(request: Request, sid: int):

    search = db.get_search(sid)

    if not search:

        return ""

    hits = db.hits_for_search(sid)
    _mark_filtered(hits, search)
    _sort_hits(hits, search)
    return templates.TemplateResponse(request, "_search_results.html", _ctx(request, search=search, hits=hits))



@app.post("/search/{sid}")
def update_search(
    sid: int,
    query: str = Form(...),
    exclude: str = Form(""),
    min_price: str = Form(""),
    max_price: str = Form(""),
    platforms: list[str] = Form([]),
    allow_sets: str | None = Form(None),
    require_shipping: str | None = Form(None),
    requirements: str = Form(""),
    new_price: str = Form(""),
    near: str | None = Form(None),
    near_km: str = Form(""),
    near_place: str = Form(""),
    route_to: str = Form(""),
    route_km: str = Form(""),
    group_name: str = Form(""),
    alt_queries: str = Form(""),
):
    old_search = db.get_search(sid)
    db.save_search({
        "query": query, "exclude": exclude, "min_price": _num(min_price),
        "max_price": _num(max_price), "platforms": platforms or None,
        "allow_sets": True, "require_shipping": bool(require_shipping),
        "requirements": requirements, "group_name": group_name, **_area_fields(near, near_km, near_place, route_to, route_km),
    }, sid)

    if old_search:
        manual = _num(new_price)
        if manual:
            if manual != old_search.get("new_price") or not old_search.get("new_price_manual"):
                db.set_new_price(sid, manual, "von Hand", True)
                scoring.rescore_search(sid)
            if old_search["query"] != query.strip():
                newprice.refresh_in_background(sid)  # Produktgrösse zur neuen Suche
        elif old_search.get("new_price_manual") or old_search["query"] != query.strip():
            db.set_new_price(sid, None, None, False)  # wieder automatisch
            newprice.refresh_in_background(sid)

    alts_changed = False
    if old_search:   # leeres Feld (FastAPI liefert dann "") = keine Alternativen
        typed = clean_alts(query, _split_alts(alt_queries))
        if typed != old_search["alt_queries"]:
            db.set_alt_queries(sid, typed)
            alts_changed = True
    search = db.get_search(sid)
    if search:
        changed = _apply_search_changes(sid, old_search, search)
        if alts_changed:  # bisher vom Vorfilter Verworfenes, das jetzt passt, nochmals prüfen
            for h in db.hits_for_search(sid, limit=5000):
                if h.get("ai_reason") == "Suchwörter fehlen im Titel" and matches_search(search, h.get("title") or ""):
                    db.reset_hit_ai(sid, h["key"])
                    changed += 1
            if not changed:
                scoring.rescore_search(sid)   # Alternative entfernt: was nur dazu passte, fällt heraus
        if old_search and db.effective_requirements(old_search) != db.effective_requirements(search):
            db.reset_search_ai(sid)  # neue Vorgaben (Suche/Gruppe): passende Treffer neu prüfen lassen
            changed = True
        if old_search and platforms and (not old_search["platforms"] or set(platforms) - set(old_search["platforms"])):
            runner.run_in_background("neue Plattformen", [sid])  # bewertet danach auch mit der KI
        elif changed:
            ai.start_background_evaluation(sid)

    return RedirectResponse(f"/search/{sid}", status_code=303)


def _apply_search_changes(sid: int, old: dict | None, search: dict) -> int:
    """Geänderte Ausschlusswörter und Set-Einstellung auf bestehende Treffer anwenden.
    Gibt die Zahl der Treffer zurück, die die KI neu prüfen muss."""
    if not old:
        return 0
    from .. import area
    reset = 0
    was, now_ = area.rejects_pickup(old), area.rejects_pickup(search)
    if was != now_:  # «nur Versand» bzw. «oder in der Nähe» geändert: Abholangebote neu einordnen
        for h in db.hits_for_search(sid, limit=5000):
            if was and h.get("ai_reason") == db.NO_SHIPPING:
                db.reset_hit_ai(sid, h["key"])
                reset += 1
            elif now_ and h.get("ai_relevant") == 1 and (h.get("ship_flag") or h.get("ai_shipping")) == "nein":
                db.set_hit_relevant(sid, h["key"], False, db.NO_SHIPPING)
    sets_changed = old["allow_sets"] != search["allow_sets"]
    words_changed = old["exclude_words"] != search["exclude_words"]
    if not (sets_changed or words_changed):
        if reset or was != now_:
            scoring.rescore_search(sid)
        return reset
    for h in db.hits_for_search(sid, limit=5000):
        is_excluded = excluded(search["exclude_words"], h.get("title"))  # wie im Prüflauf
        reason = (h.get("ai_reason") or "").lower()
        if is_excluded:
            if h.get("ai_relevant") != 0:
                db.set_hit_relevant(sid, h["key"], False, "Ausgeschlossener Begriff")
        elif reason == "ausgeschlossener begriff":
            db.reset_hit_ai(sid, h["key"])  # Wort entfernt: wieder prüfen
            reset += 1
        elif sets_changed and h.get("ai_relevant") == 0 and search["allow_sets"] and ("set" in reason or "bundle" in reason):
            db.reset_hit_ai(sid, h["key"])  # Sets jetzt erlaubt
            reset += 1
        elif sets_changed and h.get("ai_relevant") == 1 and not search["allow_sets"] and h.get("ai_set_items"):
            db.reset_hit_ai(sid, h["key"])  # Sets nicht mehr erlaubt: KI prüft, ob einzeln verkauft
            reset += 1
    scoring.rescore_search(sid)
    return reset


@app.post("/search/{sid}/newprice")
def refresh_new_price(request: Request, sid: int):
    newprice.refresh_in_background(sid)
    back = request.headers.get("referer", "")
    return RedirectResponse(f"/search/{sid}/neu-kaufen" if back.endswith("/neu-kaufen") else f"/search/{sid}", status_code=303)


@app.get("/api/gemini")
def gemini_text(ids: str = ""):
    """Angebote einer oder mehrerer Suchen als Text für Gemini (Knopf «Für Gemini kopieren»)."""
    from fastapi.responses import PlainTextResponse
    from .. import views
    return PlainTextResponse(views.gemini_prompt([int(i) for i in ids.split(",") if i.strip().isdigit()]))


@app.post("/search/{sid}/shop")
def add_shop(sid: int, url: str = Form("")):
    """Shopseite von Hand ergänzen (Produktseite): wird ab jetzt bei jeder Neupreis-Suche mitgelesen."""
    if newprice.add_shop(sid, url):
        newprice.refresh_in_background(sid)
    return RedirectResponse(f"/search/{sid}/neu-kaufen", status_code=303)


@app.get("/search/{sid}/analytics", response_class=HTMLResponse)
def analytics(request: Request, sid: int):
    """Marktlage, Lieferwege, Preis-Wert-Karte, Preisleiter und verpasste Angebote einer Suche."""
    from .. import views
    search = db.get_search(sid)
    if not search:
        return RedirectResponse("/", status_code=303)
    db.expire_ended_listings()
    return templates.TemplateResponse(request, "analytics.html", _ctx(request, search=search, views=views.build(sid)))


@app.get("/search/{sid}/neu-kaufen", response_class=HTMLResponse)
def buy_new(request: Request, sid: int):
    """Neu kaufen: passende Shopangebote mit Versand, Import und Endpreis bis zu dir."""
    from .. import views
    search = db.get_search(sid)
    if not search:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "neukaufen.html", _ctx(
        request, search=search, views=views.build(sid), options=newprice.buy_options(search)))


@app.get("/api/alternatives")
def alternatives(q: str = ""):
    """Formular «Auch suchen nach» › Vorschlagen: KI nennt andere Namen für dasselbe Produkt (nichts wird gespeichert)."""
    from fastapi.responses import JSONResponse
    return JSONResponse({"alt": ai.suggest_alternatives(q.strip()[:120]) if q.strip() else []})


@app.post("/searches/order")
async def order_searches(request: Request):
    """Übersicht per Ziehen sortiert: {"ids": [oben … unten], "groups": {id: Gruppenname oder ""}} – beides optional."""
    from fastapi.responses import JSONResponse
    data = await request.json()
    known = {s["id"] for s in db.list_searches()}
    ids = [int(i) for i in data.get("ids") or [] if str(i).isdigit()]
    if ids:
        db.set_search_order([i for i in ids if i in known])
    groups = data.get("groups") or {}
    if isinstance(groups, dict):
        db.set_search_groups({int(k): str(v or "") for k, v in groups.items() if str(k).isdigit() and int(k) in known})
    return JSONResponse({"ok": True})


@app.post("/overview/fold")
async def fold_row(request: Request):
    """Suche oder Gruppe in der Übersicht ein-/ausklappen: {"search": id} oder {"group": Name}, dazu {"folded": bool}."""
    from fastapi.responses import JSONResponse
    data = await request.json()
    on = bool(data.get("folded"))
    if str(data.get("search", "")).isdigit():
        db.set_folded("s", int(data["search"]), on)
    elif str(data.get("group") or "").strip():
        db.set_folded("g", str(data["group"]), on)
    else:
        return JSONResponse({"ok": False}, status_code=400)
    return JSONResponse({"ok": True})


@app.post("/groups")
async def save_group(request: Request):
    """Gruppe anlegen oder bearbeiten: {"old": bisheriger Name oder "", "name": neuer Name ("" = auflösen),
    "ids": Suchen, die dazugehören, "requirements": optional gemeinsame KI-Filterung}."""
    from fastapi.responses import JSONResponse
    data = await request.json()
    old = str(data.get("old") or "").strip().lower()
    name = str(data.get("name") or "").strip()[:60]
    ids = {int(i) for i in data.get("ids") or [] if str(i).isdigit()}
    changes = {}
    for s in db.list_searches():
        if name and s["id"] in ids:
            changes[s["id"]] = name
        elif old and (s.get("group_name") or "").strip().lower() == old:
            changes[s["id"]] = ""
    db.set_search_groups(changes)
    if old and old != name.lower():
        db.rename_group_settings(old, name)
    if name and "requirements" in data:
        old_gs = db.get_group_settings(name)
        old_req = (old_gs.get("requirements") or "") if old_gs else ""
        new_req = str(data.get("requirements") or "").strip()
        db.save_group_settings(name, new_req)
        if old_req != new_req:
            for sid in ids:
                db.reset_search_ai(sid)
                ai.start_background_evaluation(sid)
    if old and old in db.folded()["g"] and old != name.lower():   # umbenannt: eingeklappt bleibt eingeklappt
        db.set_folded("g", old, False)
        if name:
            db.set_folded("g", name, True)
    return JSONResponse({"ok": True})


@app.post("/search/{sid}/favorite")
async def toggle_favorite(request: Request, sid: int):
    key = ""
    if "application/json" in (request.headers.get("content-type") or ""):
        body = await request.json()
        key = str((body or {}).get("key") or "")
    else:
        form = await request.form()
        key = str(form.get("key") or "")
    if not key:
        return JSONResponse({"ok": False}, status_code=400)
    fav = db.toggle_favorite(sid, key)
    return JSONResponse({"ok": True, "favorite": fav})


@app.get("/api/search/{sid}/discover")
def api_search_discover(sid: int):
    from .. import views
    if not db.get_search(sid):
        return JSONResponse({"offers": []}, status_code=404)
    return JSONResponse({"offers": views.discover_offers(views.build(sid))})


@app.get("/api/advisor/{scope_key}")
def api_advisor_get(scope_key: str):
    return JSONResponse({"memory": db.get_advisor_memory(scope_key), "messages": db.list_advisor_messages(scope_key)})


@app.post("/api/advisor/{scope_key}/briefing")
def api_advisor_briefing(scope_key: str):
    try:
        res = advisor.run_briefing(scope_key, force=True)
        return JSONResponse({"ok": True, **res})
    except Exception as exc:
        log.warning("Berater-Analyse fehlgeschlagen: %s", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/api/advisor/new/chat")
async def api_advisor_new_chat(request: Request):
    data = await request.json()
    scope_key = str((data or {}).get("scope_key") or "").strip() or f"draft:{secrets.token_hex(4)}"
    msg = str((data or {}).get("message") or "").strip()
    question = str((data or {}).get("question") or "").strip()
    if not msg:
        return JSONResponse({"ok": False, "error": "Nachricht fehlt"}, status_code=400)
    try:
        res = advisor.draft_chat(scope_key, msg, question=question)
        return JSONResponse({"ok": True, **res})
    except Exception as exc:
        log.warning("Neue-Suche-Berater fehlgeschlagen: %s", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/api/advisor/{scope_key}/chat")
async def api_advisor_chat(request: Request, scope_key: str):
    data = await request.json()
    msg = str((data or {}).get("message") or "").strip()
    question = str((data or {}).get("question") or "").strip()
    if not msg:
        return JSONResponse({"ok": False, "error": "Nachricht fehlt"}, status_code=400)
    try:
        res = advisor.chat(scope_key, msg, question=question)
        return JSONResponse({"ok": True, **res})
    except Exception as exc:
        log.warning("Berater-Chat fehlgeschlagen: %s", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/api/advisor/{scope_key}/apply-action")
async def api_advisor_apply_action(request: Request, scope_key: str):
    data = await request.json()
    action_id = str((data or {}).get("action_id") or "").strip()
    if not action_id:
        return JSONResponse({"ok": False, "error": "Aktion fehlt"}, status_code=400)
    res = advisor.apply_action(scope_key, action_id)
    if not res.get("ok"):
        return JSONResponse(res, status_code=400)
    return JSONResponse(res)


@app.post("/api/advisor/{scope_key}/dismiss-action")
async def api_advisor_dismiss_action(request: Request, scope_key: str):
    data = await request.json()
    action_id = str((data or {}).get("action_id") or "").strip()
    if not action_id:
        return JSONResponse({"ok": False, "error": "Aktion fehlt"}, status_code=400)
    return JSONResponse(advisor.dismiss_action(scope_key, action_id))


@app.post("/api/advisor/{scope_key}/reset")
def api_advisor_reset(scope_key: str):
    db.clear_advisor(scope_key)
    return JSONResponse({"ok": True})


@app.post("/mcp")
async def mcp_http_endpoint(request: Request):
    """Streamable-HTTP MCP-Endpunkt für Antigravity/Clients im selben Netz."""
    from fastapi import Response
    from .. import mcp_server

    body = await request.json()
    resp = mcp_server.handle_jsonrpc(body)
    if resp is None:
        return Response(status_code=202)
    return JSONResponse(resp)


@app.get("/neue-suche", response_class=HTMLResponse)
def new_search_page(request: Request):
    return templates.TemplateResponse(request, "neue_suche.html", _ctx(
        request,
        draft_scope=f"draft:{secrets.token_hex(4)}",
    ))


@app.post("/search/{sid}/sort")
def sort_search(sid: int, by: str = Form("score")):
    db.set_search_sort(sid, by)
    return RedirectResponse(f"/search/{sid}", status_code=303)


@app.post("/search/{sid}/toggle")
def toggle_search(sid: int):
    s = db.get_search(sid)
    if s:
        db.set_search_active(sid, not s["active"])
    return RedirectResponse(f"/search/{sid}", status_code=303)


@app.post("/search/{sid}/delete")
def remove_search(sid: int):
    from .. import archive
    archive.snapshot(sid)  # letzter Stand bleibt im Archiv (data/archiv), auch wenn die Suche gelöscht ist
    db.delete_search(sid)
    return RedirectResponse("/", status_code=303)


@app.post("/search/{sid}/run")
def run_one(sid: int):
    runner.run_in_background("manuell", [sid])
    return RedirectResponse(f"/search/{sid}", status_code=303)


@app.post("/search/{sid}/ai")
def run_ai(sid: int):
    ai.start_background_evaluation(sid)  # im Hintergrund – die Seite zeigt den Fortschritt
    return RedirectResponse(f"/search/{sid}", status_code=303)


@app.post("/search/{sid}/images")
def analyze_images(sid: int, image_prompt: str = Form("")):
    """Fotos aller passenden Angebote mit diesem Auftrag auswerten; bleibt danach für neue Angebote aktiv."""
    prompt = image_prompt.strip()[:500]
    if db.get_search(sid):
        db.set_image_analysis(sid, prompt, bool(prompt))
        if prompt:
            ai.start_background_evaluation(sid)  # erst offene Text-Bewertungen, dann die Fotos
    return RedirectResponse(f"/search/{sid}", status_code=303)


@app.post("/search/{sid}/images/off")
def images_off(sid: int):
    search = db.get_search(sid)
    if search:  # Auftrag und bisherige Befunde bleiben, nur neue Angebote werden nicht mehr automatisch geprüft
        db.set_image_analysis(sid, search.get("image_prompt") or "", False)
    return RedirectResponse(f"/search/{sid}", status_code=303)


@app.post("/search/{sid}/hide", response_class=HTMLResponse)
def hide(sid: int, key: str = Form(...)):
    db.hide_hit(sid, key)
    db.add_manual_feedback(sid, key)
    scoring.rescore_search(sid)
    return HTMLResponse("", headers={"HX-Refresh": "true"})


@app.post("/search/{sid}/restore", response_class=HTMLResponse)
def restore_hit(sid: int, key: str = Form(...)):
    db.set_hit_relevant(sid, key, True, "Manuell eingeblendet")
    db.remove_manual_feedback(sid, key)
    scoring.rescore_search(sid)
    return HTMLResponse("", headers={"HX-Refresh": "true"})


@app.post("/search/{sid}/feedback/clear")
def clear_feedback(sid: int):
    db.clear_manual_feedback(sid)
    return RedirectResponse(f"/search/{sid}#bearbeiten", status_code=303)


@app.post("/run")
def run_all(request: Request):
    runner.run_in_background("manuell")
    if request.headers.get("HX-Request"):
        return templates.TemplateResponse(request, "_status.html", _ctx(request, running=True, runs=db.last_runs(1)))
    return RedirectResponse("/", status_code=303)


@app.get("/status", response_class=HTMLResponse)
def status(request: Request):
    return templates.TemplateResponse(request, "_status.html", _ctx(request, runs=db.last_runs(1)))


@app.get("/settings", response_class=HTMLResponse)
def settings(request: Request, test: str | None = None, saved: str | None = None):
    cfg = get_config()
    return templates.TemplateResponse(request, "settings.html", _ctx(
        request,
        sources=runner.available_sources(cfg),
        cfg=cfg,
        searches=db.list_searches(),
        weekdays=[("mon", "Montag"), ("tue", "Dienstag"), ("wed", "Mittwoch"), ("thu", "Donnerstag"),
                  ("fri", "Freitag"), ("sat", "Samstag"), ("sun", "Sonntag")],
        test=test,
        saved=saved,
        runs=db.last_runs(8),
        app_seen=db.kv_get("app_seen"),
        app_active=notify.app_active(),
    ))


@app.post("/platforms/{name}/toggle", response_class=HTMLResponse)
def toggle_platform(request: Request, name: str):
    states = db.platform_states()
    if name in states:
        db.set_platform_enabled(name, not states[name]["enabled"])
    src = next(s for s in runner.available_sources(get_config()) if s["name"] == name)
    return templates.TemplateResponse(request, "_source.html", {"request": request, "s": src})


@app.post("/ntfy/test")
def ntfy_test():
    ok = send_test(get_config())
    return RedirectResponse(f"/settings?test={'ok' if ok else 'fail'}", status_code=303)


@app.post("/settings/ntfy")
def save_ntfy(server: str = Form("https://ntfy.sh"), topic: str = Form(""), token: str = Form("")):
    save_settings("ntfy", {"server": server.strip() or "https://ntfy.sh", "topic": topic.strip(), "token": token.strip()})
    return RedirectResponse("/settings?saved=ntfy", status_code=303)


@app.post("/settings/ebay")
def save_ebay(app_id: str = Form(""), cert_id: str = Form("")):
    save_settings("ebay", {"app_id": app_id.strip(), "cert_id": cert_id.strip()})
    return RedirectResponse("/settings?saved=ebay", status_code=303)


@app.post("/settings/ai")
def save_ai(gemini_api_key: str = Form("")):
    save_settings("ai", {"gemini_api_key": gemini_api_key.strip()})
    return RedirectResponse("/settings?saved=ai", status_code=303)


@app.post("/settings/schedule")
def save_schedule(times: str = Form(""), jitter_minutes: str = Form("0"), pause_after_manual_hours: str = Form("3")):
    parts = [t for t in re.split(r"[,;\s]+", times.strip()) if t]
    valid = []
    for t in parts:
        m = re.fullmatch(r"(\d{1,2})[:.](\d{2})", t)
        if not m or int(m[1]) > 23 or int(m[2]) > 59:
            return RedirectResponse("/settings?saved=schedule-error", status_code=303)
        valid.append(f"{int(m[1]):02d}:{m[2]}")
    jitter = int(jitter_minutes) if jitter_minutes.strip().isdigit() else 0
    valid = sorted(set(valid))
    try:
        pause = min(max(float(pause_after_manual_hours.replace(",", ".")), 0.0), 48.0)
    except ValueError:
        pause = 3.0
    save_settings("schedule", {"times": valid, "jitter_minutes": min(jitter, 120), "pause_after_manual_hours": pause})
    apply_schedule(state["scheduler"], get_config())
    return RedirectResponse("/settings?saved=schedule", status_code=303)


@app.post("/settings/notify")
async def save_notify(request: Request):
    form = await request.form()
    m = re.fullmatch(r"(\d{1,2})[:.](\d{2})", str(form.get("weekly_time", "")).strip())
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        return RedirectResponse("/settings?saved=notify-error", status_code=303)
    day = str(form.get("weekly_day", "mon"))
    save_settings("ntfy", {
        "on_new": "on_new" in form, "weekly": "weekly" in form,
        "weekly_day": day if day in {"mon", "tue", "wed", "thu", "fri", "sat", "sun"} else "mon",
        "weekly_time": f"{int(m[1]):02d}:{m[2]}",
    })
    for s in db.list_searches():
        db.set_search_notify(s["id"], f"new_{s['id']}" in form, f"weekly_{s['id']}" in form)
    apply_schedule(state["scheduler"], get_config())
    return RedirectResponse("/settings?saved=notify", status_code=303)


@app.post("/ntfy/weekly")
def weekly_now():
    ok = send_weekly(get_config(), db.weekly_summary())
    return RedirectResponse(f"/settings?test={'ok' if ok else 'fail'}", status_code=303)


@app.post("/api/listing/{key:path}/generate_question", response_class=HTMLResponse)
def api_generate_question(request: Request, key: str, search_id: int = Form(...)):
    ai.generate_seller_question(key, search_id)
    h = next((x for x in db.hits_for_search(search_id, include_hidden=True, limit=5000) if x["key"] == key), None)
    if not h:
        return HTMLResponse("")
    h["search_id"] = search_id
    return templates.TemplateResponse(request, "_hit.html", _ctx(request, h=h))

@app.post("/api/listing/{key:path}/update_chat", response_class=HTMLResponse)
def api_update_chat(request: Request, key: str, search_id: int = Form(...), seller_chat: str = Form("")):
    db.update_listing_chat(key, seller_chat)
    if ai.flags_scam(seller_chat):  # eigener Vermerk «Betrug»: sofort ausblenden, auch ohne KI
        db.set_hit_relevant(search_id, key, False, db.SCAM)
        scoring.rescore_search(search_id)
    ai.reevaluate_single_listing(key, search_id)
    # Neu laden statt nur die Karte zu ersetzen: Platz in der Liste, Ausblenden und Sortierung stimmen sofort
    return HTMLResponse("", headers={"HX-Refresh": "true"})


from markupsafe import Markup as _Markup

from .. import fx as fx_rates

def _round_chf_generous(val: float) -> int:
    if val >= 100:
        return int(round(val / 5.0) * 5)
    elif val >= 20:
        return int(round(val))
    return max(1, int(round(val)))

def price_chf_html(amount, currency: str | None = "CHF", approx: bool = False):
    """Preis in CHF; Fremdwährung mit «~» und Originalbetrag. approx: geschätzt, «≈» statt «~»."""
    if amount is None:
        return "VB / k.A."
    try:
        val = float(amount)
    except Exception:
        return str(amount)
    cur = (currency or "CHF").upper().strip()
    if cur in ("€", "EUR"): cur = "EUR"
    elif cur in ("KR", "KR.", "SEK"): cur = "SEK"
    elif cur in ("$", "USD"): cur = "USD"
    elif cur in ("£", "GBP"): cur = "GBP"
    elif cur in ("CHF", "FR", "FR.", "SFR"): cur = "CHF"

    def fmt(v: float) -> str:
        return f"{v:,.0f}".replace(",", "'")

    if cur == "CHF":  # Frankenpreise genau zeigen; gerundet wird nur Geschätztes
        return _Markup(f"≈ {fmt(_round_chf_generous(val))} CHF" if approx else f"{fmt(val)} CHF")

    rates = fx_rates.rates(get_config())
    rate = rates.get(cur, 0.94)
    chf_r = _round_chf_generous(val * rate)
    return _Markup(f'{"≈ " if approx else "~"}{fmt(chf_r)} CHF <span class="orig-price">({fmt(val)} {cur})</span>')

templates.env.globals['price'] = price_chf_html
templates.env.filters['img'] = lambda url: image_url(url, large=False)
