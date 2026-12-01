# Git-Arbeitsregel (Fund)

- Nach abgeschlossenen Code-Änderungen (sobald Tests und Prüfungen erfolgreich durchgelaufen sind) immer automatisch sinnvoll committen und direkt per `git push` auf GitHub pushen, ohne vorher nachzufragen.
- Niemals sensible, lokale oder generierte Dateien committen (`config.yaml`, `data/`, Datenbanken, Keystores, `.env`, `Fund.app`, `android/fundus.apk`, `android/fundus.apk.idsig`, Backups).
- Für GitHub-Remotes immer SSH (`git@github.com:...`) verwenden.
