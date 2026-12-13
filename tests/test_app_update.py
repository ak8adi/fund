import hashlib
from pathlib import Path

from fastapi.testclient import TestClient

from fundus import APP_VERSION_CODE, APP_VERSION_NAME, db
from fundus.web import app as webapp


def test_api_health():
    with TestClient(webapp.app) as client:
        r = client.get("/api/health")
        assert r.status_code == 200
        assert r.headers.get("cache-control") == "no-store"
        data = r.json()
        assert data["status"] == "ok"
        assert data["db"] == "ok"
        assert data["version"] == APP_VERSION_NAME
        assert data["timestamp_utc"].endswith("Z")


def test_api_app_version_with_apk(tmp_path: Path, monkeypatch):
    fake_apk = tmp_path / "fundus.apk"
    payload = b"PK\x03\x04test-apk-bytes"
    fake_apk.write_bytes(payload)
    monkeypatch.setattr(webapp, "APK_PATH", fake_apk)
    webapp._APK_HASH_CACHE.clear()

    with TestClient(webapp.app) as client:
        r = client.get("/api/app-version")
        assert r.status_code == 200
        assert r.headers.get("cache-control") == "no-store"
        data = r.json()
        assert data["version_code"] == APP_VERSION_CODE
        assert data["version_name"] == APP_VERSION_NAME
        assert data["apk_available"] is True
        assert data["apk_url"] == "/app.apk"
        assert data["size_bytes"] == len(payload)
        assert data["sha256"] == hashlib.sha256(payload).hexdigest()
        assert data["release_notes"]

        dl = client.get("/app.apk")
        assert dl.status_code == 200
        assert dl.content == payload


def test_api_app_version_missing_apk(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(webapp, "APK_PATH", tmp_path / "missing.apk")
    webapp._APK_HASH_CACHE.clear()

    with TestClient(webapp.app) as client:
        r = client.get("/api/app-version")
        assert r.status_code == 200
        data = r.json()
        assert data["apk_available"] is False
        assert data["size_bytes"] == 0
        assert data["sha256"] == ""


def test_settings_and_overview_pot_ui():
    db.save_search({"query": "core sensor pro 4"})
    with TestClient(webapp.app) as client:
        home = client.get("/")
        assert home.status_code == 200
        assert "hero-card" in home.text
        assert "1 Suche · 0 Angebote" in home.text

        setup = client.get("/settings")
        assert setup.status_code == 200
        assert "OLED Dark Mode" in setup.text
        assert "App-Aktualisierung" in setup.text
        assert "/app.apk" in setup.text
        assert f"v{APP_VERSION_NAME}" in setup.text
        assert "/settings/notify" in setup.text
        assert "/settings/schedule" in setup.text


def test_eigene_weiterleitung_ohne_schema_und_host():
    """/settings/ → /settings darf nicht auf http://… zeigen (die App verliesse https), unbekannte Seiten zeigen HTML."""
    with TestClient(webapp.app) as client:
        r = client.get("/settings/", follow_redirects=False)
        assert r.status_code in (301, 307, 308)
        assert r.headers["location"] == "/settings"
        r = client.get("/gibt-es-nicht", headers={"accept": "text/html"})
        assert r.status_code == 404 and "Zur Übersicht" in r.text
        assert client.get("/api/gibt-es-nicht").headers["content-type"].startswith("application/json")
