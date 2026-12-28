"""Fund – private Gebrauchtwaren-Suche über mehrere Plattformen."""

APP_VERSION_CODE = 11
APP_VERSION_NAME = "1.6.4"
__version__ = APP_VERSION_NAME
APP_RELEASE_NOTES = (
    "• Deutlich schnellerer Kaltstart & Auswertungsaufbau (Teil-Indizes, schlankes View-SQL, kein Boot-Block)\n"
    "• Serielle KI-Warteschlange mit 429/Retry-After-Drosselung verhindert Gemini-Ratenlimits & vorzeitige Abbrüche\n"
    "• Hintergrund-Wecker (Top-Deals & Auktions-Alarme) plant sich nach stillem App-Update automatisch neu"
)
