# Durchsicht tw-recorder

Suche nach normalen Fehlern (falsche Ergebnisse, Datenverlust, fehlende
Fehlerbehandlung, offene Dateien, Sonderfälle). Keine Stil-Kritik, kein Umbau.
Fehler in Abhängigkeiten (streamlink, ffmpeg) sind nicht Teil der Durchsicht.

## Teile

- [ ] 1. Aufnahme und Remux: `recorder.py` (hier können Daten verloren gehen)
- [ ] 2. Konfiguration und Dämon: `config.py`, `daemon.py`
- [ ] 3. Twitch-API: `twitch_api.py`
- [ ] 4. Skip, Kommandozeile, Healthcheck, Logging: `skip.py`, `main.py`, `healthcheck.py`, `logging_setup.py`
- [ ] 5. Betrieb: `debian/`, `freebsd/`, Dockerfiles, Shell-Skripte
