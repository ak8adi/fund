"""Konfiguration: config.yaml + Umgebungsvariablen (FUNDUS_<ABSCHNITT>_<SCHLÜSSEL>)."""

from __future__ import annotations

import copy
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

DEFAULTS: dict[str, Any] = {
    "data_dir": "./data",
    "web": {"host": "127.0.0.1", "port": 8100, "public_url": ""},
    "schedule": {"times": ["07:40", "18:20"], "jitter_minutes": 25, "timezone": "Europe/Zurich",
                 "pause_after_manual_hours": 3,
                 "auction_alert_minutes": 60},     # so lange vor Ablauf einer Auktion nochmals prüfen und melden
    "request_delay": [4, 11],
    # Fester eigener Ausgang für alle Anfragen an Plattformen und Shops (Suche, Inserate, Bilder, Neupreis), z.B.
    # "http://100.64.0.5:8888" (tinyproxy auf einem eigenen Rechner im Tailnet). Leer = direkt über die Heim-IP.
    # Bewusst nur EIN fester Ausgang – keine wechselnden Proxys (siehe README).
    "network": {"proxy": ""},
    "ntfy": {
        "enabled": True,                                 # false: ntfy stillgelegt, Meldungen nur über die Android-App
        "auctions": False,                               # true: Auktions-Alarme trotzdem als Push über ntfy (zeitkritisch)
        "server": "https://ntfy.sh", "topic": "", "token": "", "max_per_search": 5,
        "on_new": True,                                  # Meldung bei neuen Angeboten
        "notify_min_score": 65,                          # mit KI: nur ab diesem Deal-Score (65 = A, 80 = S)
        "weekly": True, "weekly_day": "mon", "weekly_time": "08:00",  # Wochenübersicht
    },
    "ebay": {
        "app_id": "",
        "cert_id": "",
        "marketplaces": ["EBAY_CH", "EBAY_DE", "EBAY_FR", "EBAY_IT", "EBAY_AT"],
        "used_only": True,
        "home_country_only": True,
    },
    "ai": {
        "gemini_api_key": "",
    },
    # Endpreis-Rechnung (delivery.py): wohin geliefert werden kann und was Versand/Einfuhr kosten
    "delivery": {
        "home_country": "CH",
        "home_place": "Winterthur",                # Start für Fahrzeiten bei Abholung
        "addresses": ["CH", "DE"],                 # Länder mit eigener Lieferadresse
        "forwarder": "Paket4you",                  # deutsche Lieferadresse, Abholung an der Grenze
        "forwarder_address": "Hohenkrähenstrasse 22, 79798 Jestetten",
        # Versandkosten-Schätzung in CHF, wenn das Inserat keine nennt (an eine Adresse im selben Land)
        "shipping_estimate_chf": {"CH": 10, "DE": 7, "AT": 12, "FR": 15, "IT": 15, "SE": 30},
    },
    # Grobe Umrechnung für Preisfilter und Preisvergleich – gelegentlich anpassen
    "fx_to_chf": {"CHF": 1.0, "EUR": 0.94, "GBP": 1.08, "USD": 0.88, "SEK": 0.082, "NOK": 0.080, "DKK": 0.126, "PLN": 0.22},
    "platforms": {
        # Ricardo: ohne «?sort=…» – robots.txt erlaubt /de/s/…/, aber keine Suchseiten mit Parametern
        "ricardo": {"url": "https://www.ricardo.ch/de/s/{query}/", "fetcher": "http"},
        "tutti": {"url": "https://www.tutti.ch/de/q/suche?query={query}&sorting=newest", "fetcher": "http"},
        "anibis": {"url": "https://www.anibis.ch/de/q/suche?query={query}&sorting=newest", "fetcher": "http"},
        "kleinanzeigen": {"url": "https://www.kleinanzeigen.de/s-{query}/k0", "fetcher": "http"},
        "willhaben": {"url": "https://www.willhaben.at/iad/kaufen-und-verkaufen/marktplatz?keyword={query}", "fetcher": "http"},
        "markt": {"url": "https://www.markt.de/suche/{query}/", "fetcher": "http"},
        "blocket": {"url": "https://www.blocket.se/annonser/hela_sverige?q={query}", "fetcher": "http"},
    },
}


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _apply_env(cfg: dict, env: dict[str, str] | None = None) -> dict:
    """FUNDUS_NTFY_TOPIC=xyz setzt cfg['ntfy']['topic']; Listen kommagetrennt."""
    for name, raw in (env if env is not None else os.environ).items():
        if not name.startswith("FUNDUS_") or name == "FUNDUS_CONFIG":
            continue
        parts = name[len("FUNDUS_"):].lower().split("_", 1)
        if parts[0] in cfg and isinstance(cfg[parts[0]], dict) and len(parts) == 2:
            target, key = cfg[parts[0]], parts[1]
        else:
            target, key = cfg, name[len("FUNDUS_"):].lower()
        current = target.get(key)
        if isinstance(current, list):
            target[key] = [v.strip() for v in raw.split(",") if v.strip()]
        elif isinstance(current, int) and not isinstance(current, bool):
            target[key] = int(raw)
        else:
            target[key] = raw
    return cfg


@lru_cache(maxsize=8)
def _load_config(env_key: tuple[tuple[str, str], ...]) -> dict[str, Any]:
    env = dict(env_key)
    path = Path(env.get("FUNDUS_CONFIG", "config.yaml"))
    user: dict = {}
    if path.exists():
        user = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    cfg = _apply_env(_merge(DEFAULTS, user), env)
    Path(cfg["data_dir"]).mkdir(parents=True, exist_ok=True)
    return cfg


def get_config() -> dict[str, Any]:
    if hasattr(os, "environb"):
        env_key = tuple(
            sorted(
                (k.decode("utf-8", "surrogateescape"), v.decode("utf-8", "surrogateescape"))
                for k, v in os.environb.items()
                if k.startswith(b"FUNDUS_")
            )
        )
    else:
        env_key = tuple(sorted((k, v) for k, v in os.environ.items() if k.startswith("FUNDUS_")))
    return _load_config(env_key)


get_config.cache_clear = _load_config.cache_clear


def save_settings(section: str, values: dict[str, Any]) -> None:
    """Werte in config.yaml schreiben und in der laufenden Konfiguration übernehmen (ohne Neustart).
    Hinweis: Kommentare in config.yaml gehen dabei verloren."""
    cfg = get_config()
    path = Path(os.environ.get("FUNDUS_CONFIG", "config.yaml"))
    user: dict = {}
    if path.exists():
        user = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    user.setdefault(section, {}).update(values)
    path.write_text(yaml.safe_dump(user, allow_unicode=True, sort_keys=False), encoding="utf-8")
    cfg[section].update(values)
    from . import db
    db.bump()   # Lieferadressen, Versandschätzung, Kurse … fliessen in die Auswertung aller Suchen ein
