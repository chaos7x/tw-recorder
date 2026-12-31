"""Kern der Aufnahme-Schleife: Streamlink-Subprocess, Monitoring, FFmpeg-Remux."""

import contextlib
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import unicodedata
from datetime import UTC, datetime

from tw_recorder import config, skip

try:
    import fcntl
    HAS_FCNTL = True
except ImportError:
    # fcntl ist nur auf Unix verfügbar; auf anderen Plattformen läuft das
    # Skript ohne Datei-Lock-Schutz zwischen mehreren Instanzen weiter.
    fcntl = None
    HAS_FCNTL = False

from tw_recorder.twitch_api import check_stream_online, get_stream_info

logger = logging.getLogger(__name__)

# Zielendungen (filename_pattern), für die ffmpeg den MOV/MP4-Muxer nutzt
MOV_SUFFIXES = {".mov", ".mp4", ".m4v"}

# Versteckter Arbeitsname während des Remux (im selben Verzeichnis, damit das
# anschließende Umbenennen atomar ist)
REMUX_TMP_PREFIX = ".tw-recorder-remux_"

# Maximale Länge eines Dateinamens in Bytes (nicht Zeichen) auf ext4/ZFS/btrfs/xfs/UFS
NAME_MAX_BYTES = 255

# Liegengebliebene .ts: Mindestalter des letzten Schreibzugriffs und Wartezeit
# nach einem fehlgeschlagenen Versuch (Sekunden)
LEFTOVER_MIN_AGE = 300
LEFTOVER_RETRY_SEC = 6 * 3600

# Ergebnis von _monitor_recording(): warum die Aufnahme endete


ENDED = "ended"   # Stream-Ende, streamlink-Abbruch oder Stop-Signal
SPLIT = "split"   # Titel-/Kategorieänderung (split_on_title_change)
SKIPPED = "skip"  # `tw-recorder --skip KANAL` (siehe skip.py)


def _pump_subprocess_output(proc: subprocess.Popen, channel: str) -> None:
    """
    Liest die kombinierte stdout/stderr-Ausgabe eines Subprozesses zeilenweise
    und reicht sie ans Logging-System weiter, statt sie direkt auf den rohen
    Prozess-stdout/stderr durchzureichen. Ohne das würde Streamlinks Ausgabe
    am konfigurierten Datei-Handler vorbeilaufen (nur im rohen Terminal-Stream
    sichtbar, nie in der Logdatei) - genau die Information, die man bei einer
    fehlgeschlagenen Aufnahme im Nachhinein braucht.
    Läuft in einem eigenen Daemon-Thread und endet automatisch, sobald der
    Subprozess sein stdout schließt (Prozessende).
    """
    try:
        for raw_line in iter(proc.stdout.readline, ""):
            line = raw_line.rstrip()
            if line:
                logger.info(f"[streamlink/{channel}] {line}")
    except (OSError, ValueError):
        # Pipe kann geschlossen worden sein (z.B. proc.kill() während des Lesens) - unkritisch.
        pass
    finally:
        proc.stdout.close()


def _parse_recorded_filename(full_stem: str, channel: str) -> tuple[str, str, str, str, str]:
    """
    Rekonstruiert Datum, Uhrzeit, Kanal, Kategorie und Titel aus dem von
    Streamlink vergebenen .ts-Dateinamen (Pattern siehe out_pattern in
    record_loop()). Gibt (date_str, time_str, parsed_channel, category,
    full_title) zurück - category/full_title sind noch unsanitized (roh),
    Aufrufer wendet die Pfad-Sanitisierung selbst an.
    """
    # Zuerst Datum und Uhrzeit abtrennen (enthalten nie Unterstriche, nur
    # Bindestriche -> sicher via split(_, 2))
    dt_parts = full_stem.split("_", 2)
    date_str = dt_parts[0] if len(dt_parts) > 0 and dt_parts[0] else "0000-00-00"
    time_str = dt_parts[1] if len(dt_parts) > 1 and dt_parts[1] else "00-00"
    remainder = dt_parts[2] if len(dt_parts) > 2 else ""

    # Kanalname ist bereits bekannt (aus der URL) und damit zuverlässiger
    # als ein Re-Parsing des Dateinamens per Unterstrich-Split (Twitch-Namen
    # dürfen "_" enthalten, was das alte Split-Verfahren fälschlich abschnitt).
    parsed_channel = channel
    channel_prefix = f"{channel}_"

    # Kategorie steht in eckigen Klammern (siehe out_pattern) - dadurch
    # bleibt die Trennung zum Titel eindeutig, selbst wenn die Kategorie
    # selbst einen "_" enthält (z.B. durch Leerzeichen-Ersetzung). Bewusst
    # re.search() auf dem GESAMTEN remainder statt re.match() auf dem um
    # den Kanal-Präfix gekürzten Rest: out_pattern setzt den Kanalnamen seit
    # dem {author}-Fix zwar direkt (nicht mehr über Streamlinks eigenen,
    # von Twitch-Metadaten abhängigen {author}-Platzhalter) ein, ältere,
    # bereits vor diesem Fix geschriebene .ts-Dateien können aber noch mit
    # leerem Kanal-Präfix in out_dir herumliegen (z.B.
    # "2026-09-23_20-00__[]_.ts") - ein Prefix-Matching würde die Klammer
    # dort nie finden und in den naiven Fallback fallen, der die
    # Klammer-Zeichen selbst fälschlich als Teil des Titels behandelt,
    # statt sauber auf "Untitled" zurückzufallen.
    bracket_match = re.search(r'\[(.*?)\]_?(.*)$', remainder)
    if bracket_match:
        raw_category = bracket_match.group(1)
        raw_title = bracket_match.group(2).strip()
    else:
        # Altes Format ohne Klammern (Dateien von vor diesem Fix, die
        # zufällig noch in out_dir herumliegen) - bestmöglicher naiver
        # Fallback per Unterstrich-Split.
        if remainder.startswith(channel_prefix):
            rest_after_channel = remainder[len(channel_prefix):]
        else:
            rest_after_channel = remainder
        cat_title_parts = rest_after_channel.split("_", 1)
        raw_category = cat_title_parts[0] if len(cat_title_parts) > 0 else ""
        raw_title = cat_title_parts[1].strip() if len(cat_title_parts) > 1 else ""

    category = raw_category.strip() or "NoCategory"
    full_title = raw_title or "Untitled"

    return date_str, time_str, parsed_channel, category, full_title


def _unique_target_path(target):
    """
    Freier Zielpfad; existiert target schon, wird wie in yt-upload
    ein Zähler angehängt ("name_1.mkv"). Nötig, weil ffmpeg eine vorhandene
    Datei ohne -y nicht überschreibt, sich ab Version 6 dabei aber mit
    Exit-Code 0 beendet - die .ts würde dann als "erfolgreich remuxed"
    gelöscht, obwohl nichts geschrieben wurde. Zu lange Namen (z.B. japanische
    oder kyrillische Titel) werden auf NAME_MAX_BYTES gekürzt.
    """
    stem = target.stem.encode("utf-8")
    counter = 0
    while True:
        tail = f"_{counter}{target.suffix}" if counter else target.suffix
        short_stem = stem[:NAME_MAX_BYTES - len(tail.encode("utf-8"))].decode("utf-8", errors="ignore")
        candidate = target.with_name(short_stem + tail)
        if not os.path.lexists(candidate):
            return candidate
        counter += 1


def _write_xattrs(path, attrs: dict[str, str]) -> None:
    """
    Setzt dieselben Extended Attributes (Namensschema: dublincore/xdg), die
    auch yt-dlp per --xattrs schreibt - so behandeln Dateimanager/Tools
    Twitch-Aufnahmen und yt-dlp-Downloads einheitlich. Rein zusätzlich zu den
    ffmpeg-Container-Tags (nicht deren Ersatz): xattrs bleiben unabhängig vom
    Container lesbar (z.B. auch bei einer kaputten/unvollständigen Datei) und
    lassen sich nachträglich ändern, ohne die - bei mehrstündigen Aufnahmen
    ggf. sehr große - Datei per ffmpeg neu schreiben zu müssen.
    Nicht jedes Dateisystem unterstützt xattrs (z.B. FAT/exFAT, manche
    Netzwerk-Mounts) - ein OSError dabei ist keine echte Fehlfunktion, wird
    daher nur als Warnung geloggt statt die Aufnahme fehlschlagen zu lassen.
    """
    # os.setxattr() existiert nur auf Linux - auf FreeBSD/OpenBSD/macOS fehlt
    # die Funktion komplett (AttributeError statt OSError), was sonst nach
    # jedem erfolgreichen Remux bis in _remux_recording() durchschlagen würde.
    if not hasattr(os, "setxattr"):
        logger.debug("os.setxattr auf dieser Plattform nicht verfügbar - xattrs werden übersprungen.")
        return
    for name, value in attrs.items():
        try:
            os.setxattr(path, name, value.encode("utf-8"))
        except OSError as e:
            logger.warning(
                f"xattr '{name}' konnte nicht auf {path.name} gesetzt werden "
                f"(Dateisystem unterstützt evtl. keine Extended Attributes): {e}"
            )
            return


# Serialisiert das kurzzeitige Umstellen des (prozessweiten) Umask in
# _ensure_channel_dir(): ohne Lock könnten zwei Kanal-Threads ihr jeweils
# "altes" Umask überkreuz wiederherstellen und 002 dauerhaft stehen lassen.
_UMASK_LOCK = threading.Lock()


def _ensure_channel_dir(out_dir) -> None:
    """
    Legt das Kanal-Unterverzeichnis unter STORAGE_DIR mit 2775 an
    (tw-recorder:media-pipeline, g+w für fetchbridge/yt-upload/Admins - ohne
    g+w könnte fetchbridge als Gruppenmitglied, aber nicht Owner, Dateien
    dort nicht verschieben/löschen).

    Das mkdir() läuft dafür unter Umask 002 statt des Prozess-Umasks (022
    unter systemd/rc.d/Docker würde 0o777 auf 0o755 maskieren); das Setgid-Bit
    erbt das neue Verzeichnis vom Elternverzeichnis. Ein nachträgliches
    chmod(0o2775) allein reicht NICHT: die systemd-Unit setzt
    RestrictSUIDSGID=true, das per seccomp jedes chmod() mit Setgid-Bit mit
    EPERM ablehnt - die Ordner blieben dann auf 2755 (real so auf einem Host
    aufgetreten). chmod(0o2775) wird daher nur noch als Fallback versucht,
    wenn das Ergebnis trotzdem abweicht (z.B. Elternverzeichnis ohne Setgid
    im Docker-Image).

    Nur beim tatsächlichen Neuanlegen, sonst würde eine bewusste
    Admin-Anpassung bei jedem Recording-Start wieder überschrieben (derselbe
    Fix wie in debian/postinst.sh für /srv/media-pipeline selbst).
    """
    if out_dir.is_dir():
        return
    with _UMASK_LOCK:
        old_umask = os.umask(0o002)
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        finally:
            os.umask(old_umask)
    if (out_dir.stat().st_mode & 0o7777) != 0o2775:
        try:
            out_dir.chmod(0o2775)
        except OSError as e:
            logger.warning(f"Konnte Rechte von {out_dir} nicht auf 2775 setzen: {e}")


def _make_group_writable(path) -> None:
    """
    Setzt die fertige Aufnahme explizit auf 0664 (tw-recorder:media-pipeline,
    Gruppe per Setgid vom Kanal-Verzeichnis geerbt). ffmpeg legt die Datei
    sonst mit dem Prozess-Umask an (0666 & ~022 = 0644 unter systemd/rc.d/
    Docker), womit die übrigen Mitglieder der media-pipeline-Gruppe
    (yt-upload, fetchbridge, Admins) die Datei nur lesen, aber nicht ändern
    könnten - inkonsistent zu den 2775-Verzeichnissen (_ensure_channel_dir()).
    """
    try:
        path.chmod(0o664)
    except OSError as e:
        logger.warning(f"Konnte Rechte von {path.name} nicht auf 664 setzen: {e}")


def _build_out_pattern(out_dir, channel: str) -> str:
    """
    Baut das Streamlink-Ausgabepattern für die rohe .ts-Aufnahme. Kanalname
    wird direkt eingesetzt statt Streamlinks eigenen {author}-Platzhalter zu
    nutzen: der Kanal ist bereits aus der URL bekannt (record_loop()), ein
    {author}-Platzhalter müsste Streamlink dagegen erst live aus den
    Twitch-Metadaten auflösen - die können direkt nach Stream-Start noch
    nicht verfügbar sein und {author} bleibt dann leer (real beobachtet:
    "2026-09-23_20-00__[]_.ts", siehe _parse_recorded_filename()).
    Category/Titel bleiben bewusst Streamlink-Platzhalter (in eckigen
    Klammern um die Kategorie, siehe _parse_recorded_filename()), da diese
    Werte lokal nicht bekannt sind. Uhrzeit sekundengenau (%H-%M-%S) für
    Start-Timecode und RECORDING_START; _remux_recording() liest auch noch
    ältere .ts-Dateien im minutengenauen Format.
    """
    return str(out_dir / f"{{time:%Y-%m-%d_%H-%M-%S}}_{channel}_[{{category}}]_{{title}}.ts")


def _stop_process(proc: subprocess.Popen, timeout: float) -> None:
    """Beendet proc per terminate(), nach timeout Sekunden notfalls per kill()."""
    proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)


def _fetch_reference_info(url: str, cfg: dict) -> tuple[str | None, str | None]:
    """Liefert (title, category) des laufenden Streams als Referenz für die Split-Erkennung."""
    info = get_stream_info(url, cfg)
    if info and info["online"]:
        return info["title"], info["category"]
    return None, None


def _sanitize_path_component(text: str, fallback: str) -> str:
    """Ersetzt Pfad-Sonderzeichen und Whitespace-Folgen durch '_'; leer -> fallback."""
    text = re.sub(r'[/\\:*?"<>|]', '_', text)
    text = re.sub(r'[\s_]+', '_', text).strip('_')
    return text or fallback


def _parse_start_time(date_str: str, time_str: str) -> datetime | None:
    """
    Startzeit aus Datum/Uhrzeit des .ts-Namens: sekundengenau (HH-MM-SS) oder,
    bei älteren Dateien, minutengenau (HH-MM). Ziffern sind lokale Zeit, werden
    aber (wie bisher für filename_pattern) als UTC-markiertes datetime geliefert.
    """
    for fmt in ("%Y-%m-%d_%H-%M-%S", "%Y-%m-%d_%H-%M"):
        try:
            return datetime.strptime(f"{date_str}_{time_str}", fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def _build_meta_title(channel: str, category: str, full_title: str, date_str: str) -> str:
    """Baut den Container-TITLE "<Kanal> - <Kategorie>: <Titel> (<Datum>)", gekürzt auf 95 Zeichen."""
    clean_title = "".join(
        c for c in full_title
        if c.isalnum() or c in (" ", "-", "_", "!", "?", ".", "♥")
    ).strip()
    clean_title = re.sub(r'\s+', ' ', clean_title)

    prefix = f"{channel} - {category}: "
    suffix = f" ({date_str})"
    meta_title = f"{prefix}{clean_title}{suffix}"
    if len(meta_title) <= 95:
        return meta_title

    # Langer Kategoriename: auch die Kategorie kürzen, sonst sprengt schon der
    # Rahmen ohne Titel die 95 Zeichen
    max_category_len = 95 - len(f"{channel} - : ...{suffix}")
    if len(category) > max_category_len:
        prefix = f"{channel} - {category[:max_category_len].strip()}: "

    max_title_len = 95 - len(prefix) - len(suffix) - 3

    clean_title = clean_title[:max_title_len].strip() + "..." if max_title_len > 0 else "..."
    return f"{prefix}{clean_title}{suffix}"


def _latest_ts_file(out_dir, channel: str, known=None, only_new: bool = False):
    """
    Die .ts-Datei der gerade beendeten Aufnahme; None, wenn es keine gibt.
    known sind die .ts-Dateien, die schon vor dem Start da waren: eine neue
    Datei gehört sicher zu dieser Aufnahme, egal wie alt ihr letzter
    Schreibzugriff ist (z.B. lange Werbepause am Ende). Ohne neue Datei zählt
    (außer bei only_new) die neueste vorhandene, sofern jünger als 300s - so
    bekommt ein eben fehlgeschlagener Remux noch einen zweiten Versuch.
    """
    ts_files = sorted(out_dir.glob("*.ts"), key=lambda f: f.stat().st_mtime, reverse=True)
    new_files = [f for f in ts_files if f not in (known or ())]
    if known is not None and new_files:
        return new_files[0]
    if only_new:
        ts_files = new_files
    if not ts_files:
        logger.warning(
            f"Kein .ts-File für {channel} in {out_dir} gefunden - "
            "Remuxing übersprungen (Aufnahme evtl. zu kurz/fehlgeschlagen)."
        )
        return None

    latest_file = ts_files[0]
    age_sec = time.time() - latest_file.stat().st_mtime
    if age_sec >= 300:
        logger.warning(
            f"Neueste .ts-Datei für {channel} ({latest_file.name}) ist "
            f"{age_sec:.0f}s alt (Limit: 300s) - vermutlich von einem "
            "früheren Lauf, übersprungen."
        )
        return None
    return latest_file


def _discard_recording(out_dir, channel: str, known=None) -> None:
    """
    Löscht den angefangenen .ts-Teil einer per --skip abgebrochenen Aufnahme -
    nie eine schon vorher vorhandene Datei (known), z.B. eine Aufnahme, deren
    Remux kurz zuvor fehlgeschlagen ist.
    """
    try:
        latest_file = _latest_ts_file(out_dir, channel, known, only_new=True)

        if latest_file is not None:
            latest_file.unlink(missing_ok=True)
            logger.info(f"🗑️ Abgebrochene Aufnahme verworfen: {latest_file.name}")
    except OSError as e:
        logger.warning(f"Konnte abgebrochene Aufnahme für {channel} nicht löschen: {e}")


def _run_ffmpeg(cmd: list, should_abort=None) -> int | None:
    """
    Führt ffmpeg aus und liefert den Exit-Code. Mit should_abort (Callable)
    wird etwa sekündlich geprüft, ob abgebrochen werden soll; dann Rückgabe None.
    """
    if should_abort is None:
        return subprocess.run(cmd, check=False).returncode
    proc = subprocess.Popen(cmd)
    try:
        while True:
            try:
                return proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                if should_abort():
                    return None
    finally:
        if proc.poll() is None:
            _stop_process(proc, timeout=5)


def _recover_leftovers(out_dir, channel: str, cfg: dict, retry_at: dict, should_abort) -> None:
    """
    Remuxt .ts-Dateien früherer Läufe (Dienst-Stop während Aufnahme oder Remux,
    fehlgeschlagener Remux). Läuft nur, während der Kanal nicht aufgenommen
    wird; geht er live oder stoppt der Dienst, bricht should_abort ab und die
    .ts bleibt für den nächsten Versuch liegen. retry_at merkt sich je Datei,
    ab wann ein Fehlschlag erneut versucht wird.
    """
    now = time.time()
    leftovers = []
    for ts_file in sorted(out_dir.glob("*.ts")):
        st = ts_file.stat()
        # Nur eigene Aufnahmen (Name beginnt mit Datum_Uhrzeit), nichts Leeres
        # und nichts, woran gerade noch jemand schreiben könnte. abs(): ein Datum
        # weit in der Zukunft (Uhr ging vor) heißt ebenfalls, dass niemand mehr
        # schreibt - jeder Schreibzugriff würde es auf jetzt setzen.
        if (
            re.match(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}", ts_file.name)
            and st.st_size > 0
            and abs(now - st.st_mtime) >= LEFTOVER_MIN_AGE
            and time.monotonic() >= retry_at.get(ts_file, 0)
        ):
            leftovers.append(ts_file)
    # Bei gesetztem Skip nicht: die .ts könnte der zu verwerfende Teil sein
    if not leftovers or skip.is_requested(channel.lower()):
        return

    lock_file = out_dir / ".record.lock"
    with open(lock_file, "a+") as lock_fd:
        if HAS_FCNTL:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return  # andere Instanz nimmt gerade auf
        try:
            for ts_file in leftovers:
                if should_abort():
                    return
                logger.info(f"♻️ Hole liegengebliebene Aufnahme nach: {ts_file.name}")
                if not _remux_recording(out_dir, channel, cfg, ts_file=ts_file, should_abort=should_abort):
                    retry_at[ts_file] = time.monotonic() + LEFTOVER_RETRY_SEC
        finally:
            lock_file.unlink(missing_ok=True)


def _remux_recording(out_dir, channel: str, cfg: dict, known=None, ts_file=None, should_abort=None) -> bool:
    """
    Remuxt die zuletzt geschriebene .ts-Aufnahme von channel verlustfrei nach
    .mkv (Name laut filename_pattern), setzt Container-Tags und xattrs und
    löscht danach die .ts-Datei. Fehler werden nur geloggt. Mit ts_file wird
    genau diese Datei verarbeitet (siehe _recover_leftovers()). Rückgabe False
    nur bei einem Fehlschlag, nicht bei Abbruch durch should_abort.
    """
    try:
        latest_file = ts_file or _latest_ts_file(out_dir, channel, known)
        if latest_file is None:
            return True

        date_str, time_str, parsed_channel, category, full_title = (
            _parse_recorded_filename(latest_file.stem, channel)
        )
        category = _sanitize_path_component(category, "NoCategory")

        # Kürzel <3 durch ein echtes Unicode-Herz ersetzen, übrige < und > entfernen
        full_title = full_title.replace("<3", "♥")
        full_title = re.sub(r'[<>]', '', full_title)

        # Bewahrt Unicode/Umlaute, filtert Symbole/Steuerzeichen und Pfad-Sonderzeichen
        safe_title = "".join(
            char for char in full_title
            if unicodedata.category(char) not in {"So", "Sk", "Cf"} or char == "♥"
        )
        safe_title = _sanitize_path_component(safe_title, "Untitled")

        # Datum als datetime-Objekt, damit filename_pattern {time:...}-Formate nutzen kann
        dt_obj = _parse_start_time(date_str, time_str)
        if dt_obj:
            # Streamlinks {time} ist die lokale Zeit des Prozesses (TZ), nicht UTC -
            # für creation_time daher als lokale Zeit interpretieren und nach UTC umrechnen.
            start_utc = dt_obj.replace(tzinfo=None).astimezone(UTC)
        else:
            dt_obj = datetime.now(UTC)
            start_utc = None

        filename_pattern = cfg["filename_pattern"]
        try:
            target_filename = filename_pattern.format(
                time=dt_obj,
                channel=parsed_channel,
                author=parsed_channel,  # Alias für Streamlink-Kompatibilität
                title=safe_title,
                category=category
            )
        except (LookupError, ValueError, AttributeError, TypeError) as e:
            logger.warning(f"Fehler beim Formatieren von filename_pattern ({e}). Nutze Fallback-Name.")

            filename_pattern = ".mkv"
            target_filename = f"{date_str}_{time_str}_{parsed_channel}_{category}_{safe_title}.mkv"

        # Falls das Pattern keine Endung hat, erzwinge .mkv. Geprüft wird das
        # Pattern, nicht der fertige Name: ein Punkt im Titel ("Rank 1. Los
        # gehts") zählte sonst als Endung, und ffmpeg kennt dafür kein Format.
        if not re.search(r"\.[A-Za-z0-9]+$", filename_pattern):
            target_filename += ".mkv"
        final_target_path = out_dir / target_filename
        final_target_path = _unique_target_path(final_target_path)

        # ffmpeg schreibt erst in eine versteckte Datei (fetchbridge ignoriert
        # Namen mit führendem Punkt), umbenannt wird nur nach vollständigem Remux.
        # Sonst bliebe bei einem Abbruch (Dienst-Stop, Platte voll) eine
        # abgeschnittene Aufnahme unter dem endgültigen Namen in der Pipeline.
        # Reste eines hart abgebrochenen Remux räumt der nächste Lauf hier weg
        # (die .ts dazu existiert noch).
        for leftover in out_dir.glob(f"{REMUX_TMP_PREFIX}*"):
            leftover.unlink(missing_ok=True)
        tmp_path = out_dir / f"{REMUX_TMP_PREFIX}{date_str}_{time_str}{final_target_path.suffix}"

        meta_date_compact = date_str.replace("-", "") if date_str else "00000000"
        # Aufnahmestart mit Uhrzeit (wird in MKV zu DateUTC; yt-upload liest es als
        # Startzeit), ohne parsebaren Dateinamen bleibt es beim reinen Datum.
        meta_creation_time = start_utc.strftime("%Y-%m-%dT%H:%M:%SZ") if start_utc else meta_date_compact
        meta_title = _build_meta_title(parsed_channel, category, full_title, date_str)
        meta_comment = full_title

        ffmpeg_cmd = [
            "ffmpeg", "-loglevel", "error",
            "-i", str(latest_file),
            "-metadata", f"TITLE={meta_title}",
            "-metadata", f"COMMENT={meta_comment}",
            "-metadata", f"ARTIST={parsed_channel}",
            "-metadata", f"PURL=https://twitch.tv/{parsed_channel}",
            "-metadata", f"DATE={meta_date_compact}",
            "-metadata", f"creation_time={meta_creation_time}",
            # Eigenes Tag nur mit echter Startzeit: yt-upload liest ausschließlich
            # dieses (nicht creation_time, das auch aus fremden Quellen stammen kann).
            *(["-metadata", f"RECORDING_START={meta_creation_time}"] if start_utc else []),
            # Start-Timecode (lokale Zeit wie im Dateinamen, Frames immer 00) - wird
            # z.B. bei "ffmpeg -i x.mkv -c copy x.mov" zur tmcd-Timecode-Spur.
            *(["-timecode", f"{dt_obj:%H:%M:%S}:00"] if start_utc else []),
            "-map", "0:v?",  # optional: Qualität "audio_only" hat keine Videospur

            "-map", "0:a?",
            "-c", "copy",
            # MOV/MP4 verwerfen sonst eigene Tags wie RECORDING_START und PURL
            *(["-movflags", "use_metadata_tags"] if final_target_path.suffix.lower() in MOV_SUFFIXES else []),
            str(tmp_path)
        ]

        if cfg["use_ionice"] and shutil.which("ionice"):
            # Idle-I/O-Klasse (-c3): Remux bekommt nur Platten-I/O, wenn gerade
            # nichts anderes (v.a. laufende Aufnahmen anderer Kanäle) es braucht.
            ffmpeg_cmd = ["ionice", "-c3"] + ffmpeg_cmd

        returncode = _run_ffmpeg(ffmpeg_cmd, should_abort)
        if returncode is None:
            tmp_path.unlink(missing_ok=True)
            logger.info(f"Nachholen von {latest_file.name} unterbrochen (Kanal live oder Dienst-Stop), später erneut.")
        elif returncode != 0:
            tmp_path.unlink(missing_ok=True)
            logger.warning(
                f"FFmpeg-Remuxing für {channel} fehlgeschlagen (Exit-Code {returncode}) - "
                f"Rohaufnahme bleibt erhalten: {latest_file}"
            )
            return False
        else:
            _make_group_writable(tmp_path)
            # Erst nach erfolgreichem Umbenennen die .ts löschen
            tmp_path.rename(final_target_path)
            latest_file.unlink(missing_ok=True)
            logger.info(f"✅ Erfolgreich remuxed: {final_target_path.name}")
            _write_xattrs(final_target_path, {
                "user.dublincore.title": meta_title,
                "user.dublincore.contributor": parsed_channel,
                "user.dublincore.date": date_str,
                "user.dublincore.description": meta_comment,
                "user.xdg.referrer.url": f"https://twitch.tv/{parsed_channel}",
            })
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as e:
        logger.warning(f"Fehler beim FFmpeg-Remuxing für {channel}: {e}")
        return False
    return True


def _monitor_recording(proc: subprocess.Popen, url: str, channel: str, cfg: dict,
                       stop_event: threading.Event) -> tuple[str, dict]:
    """
    Überwacht einen laufenden Streamlink-Prozess bis zu dessen Ende, einem
    Stop-Signal, einem Skip-Marker (tw-recorder --skip) oder einer
    Titel-/Kategorieänderung (split_on_title_change). Lädt die Config bei
    Änderung nach, damit Einstellungen auch während einer mehrstündigen
    Aufnahme greifen. Gibt (ENDED | SPLIT | SKIPPED, cfg) zurück.
    """
    sleep_interval = cfg["sleep_interval"]
    last_title, last_category = (None, None)
    if cfg["split_on_title_change"]:
        last_title, last_category = _fetch_reference_info(url, cfg)
    last_title_check = time.monotonic()
    last_cfg_reload = time.monotonic()
    last_cfg_hash, _ = config.get_config_hash()

    while proc.poll() is None:
        if stop_event.is_set():
            _stop_process(proc, timeout=5)
            return ENDED, cfg

        if skip.is_requested(channel.lower()):
            logger.info(f"⏭️ Skip für {channel} angefordert - beende laufende Aufnahme.")
            # SIGTERM wie beim Titel-Split: streamlink schließt die .ts sauber ab
            _stop_process(proc, timeout=10)
            return SKIPPED, cfg

        if (time.monotonic() - last_cfg_reload) >= sleep_interval:
            last_cfg_reload = time.monotonic()
            current_cfg_hash, _ = config.get_config_hash()
            if current_cfg_hash != last_cfg_hash:
                last_cfg_hash = current_cfg_hash
                cfg = config.load_config()
                if cfg["split_on_title_change"] and last_title is None:
                    # Feature wurde gerade erst aktiviert -> Referenz jetzt nachträglich ermitteln
                    last_title, last_category = _fetch_reference_info(url, cfg)

        if (
            cfg["split_on_title_change"]
            and (time.monotonic() - last_title_check) >= cfg["title_check_interval"]
        ):
            last_title_check = time.monotonic()
            info = get_stream_info(url, cfg)
            if last_title is None:
                # Referenz beim Start nicht zu bekommen (API kurz gestört) -> jetzt nachholen
                if info and info["online"]:
                    last_title, last_category = info["title"], info["category"]
            elif info and info["online"] and (

                info["title"] != last_title or info["category"] != last_category
            ):
                logger.info(
                    f"✂️ Titel-/Kategorieänderung erkannt für {channel} "
                    f"('{last_title}'/'{last_category}' -> "
                    f"'{info['title']}'/'{info['category']}'). Splitte Aufnahme."
                )
                _stop_process(proc, timeout=10)
                return SPLIT, cfg

        time.sleep(1)

    return ENDED, cfg


def _start_streamlink(url: str, quality: str, channel: str, out_pattern: str, cfg: dict, extra_args: list) -> subprocess.Popen:
    """
    Startet Streamlink und leitet dessen Ausgabe in einem Hintergrund-Thread ans Logging weiter.
    extra_args stammt aus config.streamlink_extra_args(), dessen with-Block den
    gesamten Prozess umspannen muss (enthält ggf. die Token-Config-Datei).
    """
    cmd = [
        "streamlink",
        "--loglevel", cfg["streamlink_loglevel"],
        "--fs-safe-rules", "POSIX",
        *extra_args,
        "-o", out_pattern,
        url,
        quality,
    ]
    logger.debug(f"Streamlink-Kommando für {channel}: {cmd}")

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        # Ein nicht dekodierbares Byte würde sonst den Lese-Thread beenden; die
        # Pipe läuft dann voll und streamlink bleibt mitten in der Aufnahme stehen.
        encoding="utf-8",
        errors="replace",
        bufsize=1

    )
    threading.Thread(target=_pump_subprocess_output, args=(proc, channel), daemon=True).start()
    return proc


def _current_stream_id(url: str, cfg: dict) -> str | None:
    """Twitch-Stream-ID des laufenden Streams (None ohne API/offline)."""
    info = get_stream_info(url, cfg)
    if info and info["online"] and info.get("id"):
        return info["id"]
    return None


def _skip_active(channel: str, url: str, cfg: dict) -> bool:
    """True, wenn für den gerade live gesehenen Kanal ein gültiger Skip-Marker existiert."""
    if not skip.is_requested(channel):
        return False
    return skip.should_skip(channel, _current_stream_id(url, cfg))


# Aktuelle Qualität je Kanal-URL, gepflegt von daemon.sync_processes(): eine
# Änderung in der Config gilt so ab der nächsten Aufnahme, ohne die laufende
# abzubrechen.
channel_quality: dict[str, str] = {}


def _abort_when_live(url: str, cfg: dict, stop_event: threading.Event):
    """Callable für _recover_leftovers(): True bei Dienst-Stop oder sobald der Kanal live ist (Abfrage alle sleep_interval)."""
    last_check = time.monotonic()

    def should_abort() -> bool:
        nonlocal last_check
        if stop_event.is_set():
            return True
        if time.monotonic() - last_check < cfg["sleep_interval"]:
            return False
        last_check = time.monotonic()
        return check_stream_online(url, cfg)

    return should_abort


def record_loop(url: str, quality: str, stop_event: threading.Event):

    channel = url.rstrip("/").split("/")[-1]
    # Marker-Dateien sind kleingeschrieben (Twitch-Logins sind case-insensitive)
    skip_channel = channel.lower()

    # Config nur bei tatsächlicher Änderung neu laden (Hash-Vergleich), statt bei
    # jedem Poll-Tick blind neu zu parsen - spart bei vielen Kanälen Datei-I/O.
    cfg = config.load_config()
    last_outer_cfg_hash, _ = config.get_config_hash()

    # Zuletzt gemeldeter Fehler: ein Dauerzustand wird nur einmal geloggt statt bei jedem Poll
    last_error = None
    retry_at: dict = {}  # siehe _recover_leftovers()

    while not stop_event.is_set():
        try:
            current_outer_cfg_hash, _ = config.get_config_hash()
            if current_outer_cfg_hash != last_outer_cfg_hash:
                last_outer_cfg_hash = current_outer_cfg_hash
                cfg = config.load_config()

            sleep_interval = cfg["sleep_interval"]
            out_dir = cfg["storage_dir"] / channel
            _ensure_channel_dir(out_dir)
            lock_file = out_dir / ".record.lock"

            record = check_stream_online(url, cfg) and not _skip_active(skip_channel, url, cfg)
            if not record:
                _recover_leftovers(out_dir, channel, cfg, retry_at, _abort_when_live(url, cfg, stop_event))
        except Exception as e:  # noqa: BLE001 - ein Fehler hier (Speicher kurz nicht eingehängt, streamlink fehlt, ...) würde den Überwachungs-Thread beenden; er wird erst bei der nächsten Config-Änderung neu gestartet, der Kanal bliebe bis dahin unbemerkt unüberwacht
            if str(e) != last_error:
                last_error = str(e)
                logger.warning(f"Prüfung für {channel} fehlgeschlagen, versuche es weiter: {e}")
            stop_event.wait(cfg["sleep_interval"])
            continue

        if not record:
            last_error = None

        if record:
            lock_fd = None
            if HAS_FCNTL:
                try:
                    lock_fd = open(lock_file, "a+")  # noqa: SIM115
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as e:
                    if lock_fd is not None and not lock_fd.closed:
                        lock_fd.close()
                    # BlockingIOError = eine andere Instanz nimmt schon auf, alles
                    # andere (keine Rechte, Platte voll) verhindert die Aufnahme
                    if not isinstance(e, BlockingIOError) and str(e) != last_error:
                        last_error = str(e)
                        logger.warning(f"{channel} ist live, wird aber nicht aufgenommen - Lock-Datei nicht nutzbar: {e}")
                    stop_event.wait(sleep_interval)
                    continue

            outcome = ENDED
            try:
                logger.info(f"🔴 Starte Aufzeichnung für Kanal: {channel}")
                last_error = None
                known_ts = set(out_dir.glob("*.ts"))
                with config.streamlink_extra_args(cfg) as extra_args:
                    proc = _start_streamlink(url, channel_quality.get(url, quality), channel,
 _build_out_pattern(out_dir, channel), cfg, extra_args)
                    try:
                        outcome, cfg = _monitor_recording(proc, url, channel, cfg, stop_event)
                    except Exception as e:  # noqa: BLE001 - streamlink darf nie unbeaufsichtigt weiterlaufen; der bisherige Teil wird normal remuxed
                        logger.warning(f"Unerwarteter Fehler bei der Überwachung für {channel}, beende Aufnahme: {e}")
                        _stop_process(proc, timeout=10)

                if outcome == SKIPPED:
                    # Sofort an den laufenden Stream binden (der läuft ja noch),
                    # damit ein ungebundener Marker nicht den nächsten Stream trifft.
                    marker = skip.read_marker(skip_channel)
                    if marker is not None:
                        skip.bind(skip_channel, marker, _current_stream_id(url, cfg))
                    time.sleep(2)
                    # Marker inzwischen per --unskip entfernt -> Teil lieber behalten
                    if marker is None or marker["keep"]:
                        logger.info(f"⏹️ Aufzeichnung für {channel} abgebrochen (Skip). Remuxe bisherigen Teil...")
                        _remux_recording(out_dir, channel, cfg, known_ts)
                    else:
                        _discard_recording(out_dir, channel, known_ts)
                else:
                    logger.info(f"⏹️ Aufzeichnung beendet für Kanal: {channel}. Remuxe Datei...")
                    time.sleep(2)
                    _remux_recording(out_dir, channel, cfg, known_ts)

            except Exception as e:  # noqa: BLE001 - Top-Level-Boundary für den gesamten Aufnahme-Zyklus (Streamlink-Start, Monitoring, Remux); jeder Fehler hier darf den Überwachungs-Thread für diesen Kanal nicht dauerhaft beenden
                logger.warning(f"Unerwarteter Fehler bei der Aufnahme für {channel}: {e}")

            finally:
                if lock_fd is not None:
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                        lock_fd.close()
                    except OSError:
                        pass

                    lock_file.unlink(missing_ok=True)

            if stop_event.is_set():
                return

            if outcome == SKIPPED:
                # Kein 30s-Wartefenster nötig: der nächste Durchlauf sieht den
                # (jetzt gebundenen) Marker und nimmt diesen Stream nicht auf.
                continue

            if outcome == SPLIT:
                # Stream läuft nachweislich weiter (nur Titel/Kategorie geändert) ->
                # sofort neue Aufnahme starten, keine künstliche Pause nötig.
                logger.info(f"▶️ Starte nächsten Aufnahme-Abschnitt für Kanal: {channel}")
                continue

            stop_event.wait(30)

        stop_event.wait(sleep_interval)
