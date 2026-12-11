# Protokoll Fund

Gemeinsames Arbeitsprotokoll für Claude Code und Antigravity. Regeln: siehe AGENTS.md. Neueste Einträge oben.

## Konzept (Messlatte für jede Änderung)
Private Gebrauchtwaren-Suche: täglich neun Marktplätze abfragen, jedes Inserat per KI bewerten, nur die wirklich guten Angebote aufs Handy melden.
Gemeinsamer Rahmen aller vier Apps: privat, selbst gehostet, Zwei-Personen-Nutzung, Server im eigenen Netz, native Pixel-App, keine Fremd-Cloud, höchste Privatsphäre.

---

## 2026-12-11 · Claude Code
- **Was:** Stille Updates vorbereitet: Berechtigung UPDATE_PACKAGES_WITHOUT_USER_ACTION in android/AndroidManifest.xml. Geprüft: AppUpdater/AppUpdateInstallReceiver starten im stillen Pfad bei PENDING_USER_ACTION keine Activity, nur Benachrichtigung; Auto-Update standardmässig AN; /api/app-version liefert version_code und sha256 (gecached nach mtime). Version 1.6.2 (Code 9) in fundus/__init__.py. Nicht gebaut/getestet.
- **Offen:** APK bauen und einmal manuell installieren (stilles Update greift erst ab dieser Version); Stille Installation klappt nur, wenn Fund selbst installiert hat und das Update frühestens ca. 24 h nach der letzten Aktualisierung kommt, sonst Benachrichtigung; APK-Endpunkt ohne Login (nur Tailnet); Keystore-Backup.
- **Entscheidungen:** Klartext-HTTP: kein usesCleartextTraffic im Manifest, Ziel-SDK 35 = aus; build-android.sh verlangt https. Keine Auth, da App ohne Login.

## 2026-12-11 · Claude Code
- **Was:** Projekt analysiert (Stack, Build, Signierung, Verteilung, Datenschutz). Protokoll-System eingeführt: PROTOKOLL.md, AGENTS.md, CLAUDE.md, GEMINI.md, .agent/rules/protokoll.md. Konzept in einem Satz festgehalten.
- **Offen:** Stiller Hintergrund-Updater (ohne Installationsdialog) für die Pixel-Geräte; APK-Download-Endpunkt absichern; Klartext-HTTP im Manifest abschalten; Keystore-Backup; README/PROGRESS sind veraltet.
- **Entscheidungen:** Verlauf künftig nur hier. Infrastruktur-Details nur im unversionierten ../PROTOKOLL.md.
