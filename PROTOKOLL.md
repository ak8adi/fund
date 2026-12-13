# Protokoll Fund

Gemeinsames Arbeitsprotokoll für Claude Code und Antigravity. Regeln: siehe AGENTS.md. Neueste Einträge oben.

## Konzept (Messlatte für jede Änderung)
Private Gebrauchtwaren-Suche: täglich neun Marktplätze abfragen, jedes Inserat per KI bewerten, nur die wirklich guten Angebote aufs Handy melden.
Gemeinsamer Rahmen aller vier Apps: privat, selbst gehostet, Zwei-Personen-Nutzung, Server im eigenen Netz, native Pixel-App, keine Fremd-Cloud, höchste Privatsphäre.

---

## 2026-12-13 · Claude Code
- **Was:** (1) Übersicht schneller: Auswertung je Suche wird nur noch verworfen, wenn sich diese Suche ändert. SQLite-Trigger pflegen `build_stamp` (je Suche ein Zähler, bei Änderungen an `hits`, `searches`, `listings`); `db.bump()` nur noch für globale Änderungen (Einstellungen, Geo). Hintergrund-Thread «fund-warm» hält die Übersicht warm. GZip, statische Dateien über `static_url()` mit Inhalts-Hash und immutable-Cache, htmx 2.0.4 liegt lokal in `web/static` (kein Fremdserver mehr). Übersicht serverseitig ca. 0.06 s statt 2.2 s, 29 KB statt 187 KB. (2) Darstellung Handy: KI-Felder sprengten die Seite (bis 4'600 px breit; dadurch verschwanden in der App Kopfzeile und untere Leiste und Suchen liessen sich kaum antippen) → Raster mit `minmax(0,1fr)`, `overflow-x: clip` auf `html`/`main`. Zeilen der Übersicht als Raster, Gruppenkopf, Fokus-Karten, Suchseite, Formulare, Analytics, Neu kaufen; Herunterziehen löst nur noch bei klarer Geste aus; eigene Fehlerseite `fehler.html`. (3) Server schickt eigene Weiterleitungen ohne Schema/Host (vorher `http://…` → App öffnete den Browser). (4) App 1.6.3 (Code 10): eigene Seite über Schema/Host/Port, http auf eigenem Host wird auf https gehoben, kein Mehrfach-Laden, Zustand bleibt bei Drehen/Hintergrund, Insets für System-Leisten und Tastatur, `alert`/`confirm` funktionieren (Suche löschen ging in der App nie). APK gebaut, `/api/app-version` meldet 1.6.3. 200 Tests grün. Commits d138c6c, 5be71b3, ba57d69.
- **Offen:** Auf dem echten Pixel bestätigen: stilles Update auf 1.6.3, Tastatur verdeckt keine Felder, Benachrichtigungs-Tipp öffnet die richtige Suche. Android-17-Emulator liess sich nicht starten, geprüft wurde auf Android 16. Gemini antwortet sehr oft mit 429 (Kontingent) – Hintergrund-Auswertung prüfen/drosseln. Erster Seitenaufruf direkt nach einem Dienst-Neustart dauert 1.5–3 s (Auswertung wird dann erst aufgebaut).
- **Entscheidungen:** Cache-Vertrag geändert: `test_overview_is_cached_until_data_changes` prüft jetzt «nur die betroffene Suche wird neu gebaut». Wer neue Tabellen in die Übersicht einfliessen lässt, braucht dafür Trigger oder `db.bump()`. Statische Dateien in Templates immer über `static_url()`. Vor der Trigger-Migration DB-Sicherung `data/fundus-sicherung-20261213.db` (nicht versioniert, kann nach einigen Tagen weg).

## 2026-12-11 · Claude Code
- **Was:** Stille Updates vorbereitet: Berechtigung UPDATE_PACKAGES_WITHOUT_USER_ACTION in android/AndroidManifest.xml. Geprüft: AppUpdater/AppUpdateInstallReceiver starten im stillen Pfad bei PENDING_USER_ACTION keine Activity, nur Benachrichtigung; Auto-Update standardmässig AN; /api/app-version liefert version_code und sha256 (gecached nach mtime). Version 1.6.2 (Code 9) in fundus/__init__.py. Nicht gebaut/getestet.
- **Offen:** APK bauen und einmal manuell installieren (stilles Update greift erst ab dieser Version); Stille Installation klappt nur, wenn Fund selbst installiert hat und das Update frühestens ca. 24 h nach der letzten Aktualisierung kommt, sonst Benachrichtigung; APK-Endpunkt ohne Login (nur Tailnet); Keystore-Backup.
- **Entscheidungen:** Klartext-HTTP: kein usesCleartextTraffic im Manifest, Ziel-SDK 35 = aus; build-android.sh verlangt https. Keine Auth, da App ohne Login.

## 2026-12-11 · Claude Code
- **Was:** Projekt analysiert (Stack, Build, Signierung, Verteilung, Datenschutz). Protokoll-System eingeführt: PROTOKOLL.md, AGENTS.md, CLAUDE.md, GEMINI.md, .agent/rules/protokoll.md. Konzept in einem Satz festgehalten.
- **Offen:** Stiller Hintergrund-Updater (ohne Installationsdialog) für die Pixel-Geräte; APK-Download-Endpunkt absichern; Klartext-HTTP im Manifest abschalten; Keystore-Backup; README/PROGRESS sind veraltet.
- **Entscheidungen:** Verlauf künftig nur hier. Infrastruktur-Details nur im unversionierten ../PROTOKOLL.md.
