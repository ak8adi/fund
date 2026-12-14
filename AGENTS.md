# Git-Arbeitsregel (gilt für Claude Code UND Antigravity)

- Nach abgeschlossenen Code-Änderungen (sobald Tests und Prüfungen erfolgreich durchgelaufen sind) **immer automatisch** sinnvoll committen und direkt per `git push` auf GitHub pushen, ohne vorher nachzufragen.
- Niemals sensible, lokale oder generierte Dateien committen (`config.yaml`, `data/`, Datenbanken, Keystores, `.env`, `*.app`, `*.apk`, `*.idsig`, Backups).
- Für GitHub-Remotes immer SSH (`git@github.com:...`) verwenden.

# Chat-Antwortregel

- Im Chat immer extrem kurz, klar und ohne Gelaber: nur **Gemacht**, **Nicht gemacht / Offen** und **Entscheidung / Empfehlung** (leere Punkte weglassen; ausführlicher nur auf ausdrückliche Nachfrage).

# Protokoll-Regel (gilt für Claude Code UND Antigravity)

Dieses Projekt wird abwechselnd mit Claude Code und Antigravity bearbeitet. Damit beide immer den aktuellen Stand kennen:

1. VOR der Arbeit lesen: `PROTOKOLL.md` in diesem Projekt und `../PROTOKOLL.md` (projektübergreifend: Umgebung, Emulator, Updater, Pixel-Geräte).
2. NACH jedem abgeschlossenen Arbeitsschritt einen Eintrag ANHÄNGEN (oben, neueste zuerst) im Format:
   `## JJJJ-MM-TT · Werkzeug (Claude Code | Antigravity)` dann Stichpunkte: **Was** (geändert, gebaut, getestet, Version), **Offen** (nächste Schritte, bekannte Probleme), **Entscheidungen** (warum so).
3. Kurz und konkret, Dateinamen nennen. Keine Geheimnisse, Tokens, Passwörter, Hostnamen, IP-Adressen oder personenbezogene Daten ins Protokoll (das Projekt-Protokoll wird nach GitHub gepusht; Infrastruktur-Details gehören nur in `../PROTOKOLL.md`, das nicht versioniert ist).
4. Jede Änderung wird am Konzept in `PROTOKOLL.md` (Abschnitt "Konzept") gemessen. Was nicht dazu passt, zuerst besprechen.
5. `PROGRESS.md`/`README.md` werden nicht mehr als Verlauf gepflegt; der Verlauf steht nur noch in `PROTOKOLL.md`.
