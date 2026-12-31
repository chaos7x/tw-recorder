# Durchsicht tw-recorder

Suche nach normalen Fehlern (falsche Ergebnisse, Datenverlust, fehlende
Fehlerbehandlung, offene Dateien, Sonderfälle). Keine Stil-Kritik, kein Umbau.
Fehler in Abhängigkeiten (streamlink, ffmpeg) sind nicht Teil der Durchsicht.
Jeder behobene Fehler hat einen Test, der mit dem alten Code scheitert
(Ausnahme: `KillMode` in der systemd-Unit, nur von Hand nachgestellt).

## Teile

- [x] 1. Aufnahme und Remux: `recorder.py`
- [x] 2. Konfiguration und Dämon: `config.py`, `daemon.py`
- [x] 3. Twitch-API: `twitch_api.py`
- [x] 4. Skip, Kommandozeile, Healthcheck, Logging: `skip.py`, `main.py`, `healthcheck.py`, `logging_setup.py`
- [x] 5. Betrieb: `debian/`, `freebsd/`, Dockerfiles, Shell-Skripte

## Behoben

### Datenverlust
- Gleicher Zielname: die zweite Aufnahme wurde gelöscht (ffmpeg >= 6 schreibt nichts, endet aber mit 0). Jetzt `_1`, `_2`, …
- Abgebrochener Remux (Dienst-Stop, Platte voll) hinterließ eine halbe `.mkv` unter echtem Namen, ohne Meldung.
- `--skip` konnte die `.ts` einer früheren Aufnahme löschen.
- Tippfehler in einem Config-Wert beendete beim Hot-Reload den Dämon samt laufender Aufnahmen.
- Lesefehler in der Config (doppelter Kanal, Rechte, Latin-1-Umlaut) stoppte laufende Aufnahmen.
- Fehler in der Überwachung ließ streamlink ohne Aufsicht weiterlaufen, ohne Remux.
- Ungültige Zeichen in der streamlink-Ausgabe hielten die Aufnahme an (Pipe lief voll).

### Aufnahme fehlt oder bleibt als `.ts` liegen
- Vorübergehender Fehler vor dem Start (Speicher nicht eingehängt, streamlink fehlt) beendete die Überwachung des Kanals.
- Mitten in der Antwort getrennte Twitch-Verbindung: dasselbe, auch während einer Aufnahme.
- Nicht nutzbare `.record.lock`: Kanal wurde ohne Meldung nie aufgenommen.
- Remux scheiterte bei Punkt im Titel (Pattern ohne Endung), zu langem Namen, `audio_only`, `{}` im Pattern.
- Liegengebliebene `.ts` (Dienst-Stop, fehlgeschlagener Remux) wurden nie nachgeholt. Jetzt automatisch, sobald der Kanal offline ist (Entscheidung von Marc).
- Eigene `.ts` mit über 300 s altem letzten Schreibzugriff wurde übergangen.
- Liegengebliebene `.ts` mit Änderungsdatum in der Zukunft (Uhr ging vor) wurde nicht nachgeholt (1.10.1).
- Nicht lesbarer Skip-Marker: Aufnahme startete und stoppte endlos.

### Falsches Ergebnis
- `stream_quality` wurde nie benutzt; geänderte Kanal-Qualität wirkte erst nach Neustart.
- Titel-Split fiel für den ganzen Stream aus, wenn die erste Abfrage scheiterte.
- TITLE-Tag über 95 Zeichen bei langer Kategorie.
- Dienst-Stop dauerte immer 10 s; Ausgabe-Pipe und beendeter Prozess blieben offen.
- Heartbeat aus der Zukunft (Uhr zurückgestellt) galt als gesund, auch bei totem Dämon (1.10.1).
- `--skip ""` endete mit Exit-Code 0. Ungültiges `HEALTH_STALE_SECONDS` und binäre Credentials-Datei stürzten ab.
- init.d: zweites `start` startete einen zweiten Dämon, `restart` bei gestopptem Dienst startete nichts.
- systemd-Unit: ein Dienst-Stopp brach auch einen fast fertigen Remux ab, weil das Signal an alle Prozesse ging. Jetzt `KillMode=mixed`.
- `docker run IMAGE -v` startete statt tw-recorder ein Programm namens `-v` (`entrypoint.sh`).

## Verdacht / offen (nicht geändert)

- Bei `split_on_title_change` läuft der Remux des fertigen Abschnitts, bevor die nächste Aufnahme startet: bei großen Abschnitten fehlt so viel vom Stream, wie der Remux dauert. Abhilfe wäre ein Remux im Hintergrund (Umbau).
- **`retry` / `STREAMLINK_RETRY`** ist dokumentiert, wird aber nirgends an streamlink übergeben. `--retry-streams` würde das Verhalten nach Stream-Ende ändern, daher nur notiert.
- `.record.lock` wird nach dem Entsperren gelöscht: mit zwei Instanzen gibt es ein sehr kleines Zeitfenster für eine Doppelaufnahme. Nicht löschen hieße, dass Kanalordner nie leer werden (fetchbridge räumt leere Ordner auf).
- Derselbe Kanal in zwei Schreibweisen (`Foo` und `foo`) wird doppelt aufgenommen.
- Aufnahmestart in der doppelten Stunde der Zeitumstellung im Herbst: `RECORDING_START` kann um 1 h falsch sein, der Dateiname enthält keine Zeitzone.
- Config wird genau im Moment des Speicherns gelesen (Datei kurz leer): Kanäle gelten als entfernt, beim nächsten Durchlauf (5 s) starten sie neu.
- streamlink-Aufruf im Online-Check ohne Twitch-Zugangsdaten hat kein Zeitlimit.
- Skip bei gestörter API und gleichzeitigem Stream-Ende: der ungebundene Marker trifft den nächsten Stream.
- `TWITCH_CREDENTIALS_FILE` gesetzt, aber nicht lesbar: bleibt absichtlich ohne Meldung (so dokumentiert).
- `filename_pattern` mit Unterordner: der Ordner wird nicht angelegt, der Remux scheitert (jetzt mit Meldung).

## Ungeprüft

- Kein Lauf gegen echtes Twitch, kein echter Host mit systemd/ZFS, kein Devuan, kein FreeBSD. Geprüft mit echtem ffmpeg und nachgebautem streamlink.
- rc.d-Skript, Paketbau und Dockerfiles nur gelesen, dort kein Fehler gefunden.

## Werkzeuge

- ruff: ohne Befund. mypy: 6 Meldungen, alle nur fehlende Typangaben.
- pylint: im Wesentlichen `logging-fstring`, `global`, `open` ohne encoding bei der leeren Lock-Datei und das absichtlich breite `except` in `record_loop()`; alle harmlos.
