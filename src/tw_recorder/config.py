"""
Konfiguration & Standard-Pfade.

Enthält alle Laufzeit-Einstellungen als Modul-Globals sowie load_config()/
get_config_hash() für das Hot-Reload-Verhalten. Andere Module referenzieren
diese Werte als `config.NAME`, damit sie nach einer Änderung den aktuellen
Wert sehen statt einer beim Import eingefrorenen Kopie.
"""

import configparser
import contextlib
import hashlib
import logging
import os
import stat
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

APP_NAME = "tw-recorder"

# Standard-Konfigurationspfade
CONFIG_FILE = Path(os.getenv("CONFIG_FILE", "/etc/tw-recorder/recorder.conf"))
CONF_D_DIR = Path(os.getenv("CONF_D_DIR", "/etc/tw-recorder/conf.d"))


# STORAGE_DIR zeigt einheitlich (Docker wie Bare-Metal) auf das gemeinsame
# Uebergabeverzeichnis der Pipeline statt auf einen rein privaten,
# Package-relativen Pfad oder den inzwischen abgeloesten /storage-Mountpunkt:
# tw-recorder ist hier nur der Schreiber, fetchbridge liest von genau
# demselben Pfad (dessen SOURCE_DIR) weiter - identisch zum Docker-Compose-
# Setup, wo beide Container denselben Host-Pfad mounten. Das .deb-Postinst
# legt dieses Verzeichnis mit einer gemeinsamen Gruppe an, damit beide
# Systemuser (tw-recorder, fetchbridge) tatsaechlich zugreifen koennen.
STORAGE_DIR = Path("/srv/media-pipeline/recordings")


def _default_health_dir() -> str:
    """
    Verzeichnis der Heartbeat-Datei: /var/run/tw-recorder, sofern der Init-Dienst
    es angelegt hat (systemd RuntimeDirectory=, init.d bzw. FreeBSD-rc.d per
    install -d). Es gehört dem Dienstuser - ein anderer lokaler User kann die
    Datei dort weder vorab anlegen noch per Symlink unterschieben, anders als
    unter festem Namen im gemeinsamen /tmp. Außerdem findet so auch ein
    manueller `tw-recorder --healthcheck` außerhalb des PrivateTmp-Namespace der
    Unit die Datei. /var/run statt /run: unter Linux ein Symlink auf /run,
    unter FreeBSD der übliche Ort. Sonst (Docker, manueller Aufruf) wie bisher
    das Temp-Verzeichnis.
    """
    run_dir = "/var/run/tw-recorder"
    return run_dir if os.path.isdir(run_dir) else tempfile.gettempdir()


# Heartbeat-Datei für den Healthcheck (z.B. Docker HEALTHCHECK). run_daemon()
# aktualisiert sie bei jedem Schleifendurchlauf; ein separater, sehr
# leichtgewichtiger Aufruf desselben Skripts (--healthcheck) prüft nur, ob
# sie frisch genug ist - ohne Config zu laden, damit der Aufruf schnell ist
# und keine Nebenwirkungen hat.
HEALTH_FILE = Path(os.getenv("HEALTH_FILE", str(Path(_default_health_dir()) / "tw-recorder.health")))
# Marker-Verzeichnis für `tw-recorder --skip` (siehe skip.py): neben der
# Heartbeat-Datei unter /var/run/tw-recorder (tmpfs, ein Reboot leert es), im
# Temp-Fallback mit eindeutigem Namen. Der Dämon legt es selbst an.
SKIP_DIR = Path(os.getenv("SKIP_DIR", str(
    Path("/var/run/tw-recorder/skip") if os.path.isdir("/var/run/tw-recorder")
    else Path(tempfile.gettempdir()) / "tw-recorder-skip"
)))
# Wie alt die Heartbeat-Datei maximal sein darf, bevor --healthcheck als
# "unhealthy" gilt. Grosszügig über dem run_daemon()-Zyklus (5s) bemessen.
try:
    HEALTH_STALE_SECONDS = int(os.getenv("HEALTH_STALE_SECONDS", "60"))
except ValueError:
    logger.warning("Ungültiger Wert für HEALTH_STALE_SECONDS - nutze 60.")
    HEALTH_STALE_SECONDS = 60


_conf_d_warned = False


def _conf_d_files() -> list[Path]:
    """
    Sortierte *.conf aus CONF_D_DIR. Ist das Verzeichnis zwar vorhanden, aber
    für den aufrufenden User nicht lesbar (Paket-Standard root:<dienst> 0750,
    z.B. bei einem manuellen Aufruf als normaler User), liefert glob()
    stillschweigend eine leere Liste - deshalb hier einmal pro Prozess eine
    Warnung, statt conf.d unbemerkt zu ignorieren.
    """
    global _conf_d_warned
    if not CONF_D_DIR.is_dir():
        return []
    if not os.access(CONF_D_DIR, os.R_OK | os.X_OK):
        if not _conf_d_warned:
            logger.warning(f"{CONF_D_DIR} ist für diesen User nicht lesbar und wird übersprungen.")
            _conf_d_warned = True
        return []
    return sorted(CONF_D_DIR.glob("*.conf"))


def _load_twitch_credentials_file() -> dict:
    """
    Liest optional eine KEY=VALUE-Datei mit Twitch-Credentials aus dem in
    TWITCH_CREDENTIALS_FILE angegebenen Pfad - analog zu yt-uploads
    CREDENTIALS_FILE: ein einzelner, frei konfigurierbarer Pfad statt einer
    $CREDENTIALS_DIRECTORY-spezifischen Sonderlogik. tw-recorder weiß dabei
    nichts von systemd-Credentials - es liest einfach "die Datei, deren Pfad
    in TWITCH_CREDENTIALS_FILE steht", ob das nun ein gewöhnlicher Pfad ist
    oder (via systemd Environment=TWITCH_CREDENTIALS_FILE=%d/twitch-secrets,
    siehe README) eine von LoadCredentialEncrypted= entschlüsselte Kopie in
    $CREDENTIALS_DIRECTORY.

    Bewusst Environment= (ein einzelner Wert) statt EnvironmentFile=%d/...
    (eine ganze, bulk-eingelesene Datei) im dazugehörigen systemd-Override:
    Letzteres hat sich real als unzuverlässig erwiesen (der %d-Specifier
    wurde dort nicht wie erwartet aufgelöst, Symptom war "Failed to load
    environment files"/eine Restart-Crashloop des gesamten Diensts).
    Environment=NAME=%d/... funktioniert dagegen zuverlässig - genau das
    Muster, das yt-uploads CREDENTIALS_FILE bereits nutzt.

    Gibt bei fehlendem TWITCH_CREDENTIALS_FILE oder fehlender/nicht lesbarer
    Datei ein leeres dict zurück - kein Fehlerfall, das Feature ist rein
    optional und muss bare-metal-Installationen ohne systemd-creds nicht
    betreffen.
    """
    cred_path = os.environ.get("TWITCH_CREDENTIALS_FILE")
    if not cred_path:
        return {}

    try:
        lines = Path(cred_path).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return {}

    result = {}

    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        result[key.strip()] = value.strip().strip('"').strip("'")
    return result


def get_config_files_state() -> dict:
    """Erstellt ein Mapping von Dateipfad zu MD5-Hash für die Haupt-Config und conf.d."""
    files_state = {}
    config_files = []

    if CONFIG_FILE.is_file():
        config_files.append(CONFIG_FILE)
    config_files.extend(_conf_d_files())

    for f in config_files:
        with contextlib.suppress(OSError):
            files_state[f] = hashlib.md5(f.read_bytes(), usedforsecurity=False).hexdigest()

    return files_state


def get_config_hash() -> tuple[str, dict]:
    """Berechnet den Gesamt-Hash und gibt den detaillierten Status aller Dateien zurück."""
    state = get_config_files_state()
    combined = hashlib.md5(usedforsecurity=False)
    for f in sorted(state.keys()):
        combined.update(f.name.encode())
        combined.update(state[f].encode())
    return combined.hexdigest(), state


def _get_value(parser, section: str, key: str, env_name: str, default: str) -> str:
    """Config-Datei -> Env-Var -> default; ein leerer Eintrag zählt jeweils als nicht gesetzt."""
    value = parser.get(section, key, fallback=None)
    return (value or "").strip() or os.getenv(env_name, "").strip() or default


def _get_int(parser, section: str, key: str, env_name: str, default: int, minimum: int = 0) -> int:
    """
    Wie _get_value() für Ganzzahlen. Ein ungültiger Wert ergibt eine Warnung
    und den Standardwert statt einer Exception: load_config() läuft auch beim
    Hot-Reload, ein Tippfehler ("15s") würde sonst mitten in laufenden
    Aufnahmen den ganzen Dämon beenden.
    """
    raw = _get_value(parser, section, key, env_name, str(default))
    try:
        value = int(raw)
        if value >= minimum:
            return value
    except ValueError:
        pass
    logger.warning(f"Ungültiger Wert für {key} ({env_name}): {raw!r} - nutze {default}.")
    return default


def _get_bool(parser, section: str, key: str, env_name: str, default: str) -> bool:
    """Boolean aus Config-Datei bzw. Env-Var, bei ungültigem Wert Warnung statt Exception (siehe _get_int())."""
    env_value = os.getenv(env_name, default).lower() == "true"
    raw = (parser.get(section, key, fallback=None) or "").strip()
    if not raw:
        return env_value
    if raw.lower() not in parser.BOOLEAN_STATES:
        logger.warning(f"Ungültiger Wert für {key}: {raw!r} (erlaubt: true/false) - nutze {str(env_value).lower()}.")
        return env_value
    return parser.BOOLEAN_STATES[raw.lower()]


def load_config():
    """Liest die INI-Konfigurationsdatei und ein conf.d-Verzeichnis ein mit Fallback auf Environment Variables."""
    config = configparser.ConfigParser(
        interpolation=None,
        delimiters=('=',),
        comment_prefixes=('#', ';'),
        allow_no_value=True
    )
    config.optionxform = str

    # 1. Sammle alle gültigen Config-Dateien in der gewünschten Ladereihenfolge
    config_files = []

    # Haupt-ConfigFile zuerst
    if CONFIG_FILE.is_file():
        config_files.append(CONFIG_FILE)

    # conf.d-Verzeichnis scannen (alphabetisch sortiert)
    config_files.extend(_conf_d_files())

    # 2. Dateien einzeln einlesen (spätere Dateien überschreiben frühere Werte).
    # Bewusst NICHT config.read(config_files, ...) mit der ganzen Liste auf
    # einmal: ConfigParser.read() bricht beim ersten Parse-Fehler in der Liste
    # komplett ab, wodurch jede DANACH folgende Datei (auch eine gültige!)
    # stillschweigend gar nicht mehr gelesen wird - ein Tippfehler in einer
    # frühen conf.d-Datei würde sonst alle alphabetisch späteren unsichtbar
    # deaktivieren, ohne dass das aus der Warnung ersichtlich wäre.
    # Und bewusst config.read_file() auf einem selbst geöffneten Handle statt
    # config.read(f, ...): Letzteres öffnet die Datei intern und FÄNGT einen
    # dabei auftretenden OSError (z.B. Permission denied, falls eine
    # conf.d-Datei versehentlich dem falschen User/einer falschen Gruppe
    # gehört) STILL AB, ohne ihn je an aufrufenden Code durchzureichen - das
    # except unten würde so einen Fall nie sehen, die Datei würde ohne jede
    # Warnung einfach ignoriert. Mit dem eigenen open() landet ein
    # Berechtigungsfehler dagegen in unserem eigenen except.
    read_errors = CONF_D_DIR.is_dir() and not os.access(CONF_D_DIR, os.R_OK | os.X_OK)
    for f in config_files:

        try:
            with open(f, encoding="utf-8") as fp:
                config.read_file(fp, source=str(f))
        except (OSError, configparser.Error, UnicodeDecodeError) as e:
            read_errors = True
            logger.warning(f"Fehler beim Lesen von {f}: {e}")

    # General / Output Settings
    storage_dir = Path(_get_value(config, "general", "storage_dir", "STORAGE_DIR", str(STORAGE_DIR)))
    sleep_interval = _get_int(config, "general", "sleep_interval", "SLEEP_INTERVAL", 15, minimum=1)
    filename_pattern = _get_value(config, "general", "filename_pattern", "OUTPUT_FILENAME_PATTERN", "{time:%Y-%m-%d_%H-%M}_{channel}_{title}.mkv")
    log_file = _get_value(config, "general", "log_file", "LOG_FILE", "")

    # Twitch Credentials - Fallback-Reihenfolge: Config-Datei -> TWITCH_CREDENTIALS_FILE
    # (siehe _load_twitch_credentials_file()) -> Env-Var direkt.
    # Ein Eintrag ohne "=" liefert None (allow_no_value), daher "or ''".
    credential_env = _load_twitch_credentials_file()
    client_id = (config.get(
        "twitch", "client_id",
        fallback=credential_env.get("CLIENT_ID") or os.getenv("CLIENT_ID", os.getenv("TWITCH_CLIENT_ID", ""))
    ) or "").strip()
    client_secret = (config.get(
        "twitch", "client_secret",
        fallback=credential_env.get("CLIENT_SECRET") or os.getenv("CLIENT_SECRET", os.getenv("TWITCH_CLIENT_SECRET", ""))
    ) or "").strip()
    user_token = (config.get(
        "twitch", "user_token",
        fallback=credential_env.get("TWITCH_USER_TOKEN") or os.getenv("TWITCH_USER_TOKEN", "")
    ) or "").replace("oauth:", "").strip()

    # Streamlink Defaults
    default_quality = _get_value(config, "streamlink", "stream_quality", "STREAM_QUALITY", "best")
    streamlink_loglevel = _get_value(config, "streamlink", "loglevel", "STREAMLINK_LOGLEVEL", "info")
    streamlink_retry = _get_int(config, "streamlink", "retry", "STREAMLINK_RETRY", 30)
    webbrowser_enabled = _get_bool(config, "streamlink", "webbrowser", "STREAMLINK_WEBBROWSER", "false")

    # Split der Aufnahme bei Titel-/Kategorieänderung (nur mit Twitch API möglich)
    split_on_title_change = _get_bool(config, "streamlink", "split_on_title_change", "SPLIT_ON_TITLE_CHANGE", "false")
    title_check_interval = _get_int(config, "streamlink", "title_check_interval", "TITLE_CHECK_INTERVAL", 90)

    # ionice für den FFmpeg-Remux nutzen (Idle-I/O-Klasse), damit der Remux
    # laufende Aufnahmen auf HDDs nicht ausbremst (nur relevant bei mehreren
    # gleichzeitigen Kanälen). Wird automatisch ignoriert, falls ionice nicht
    # installiert ist (z.B. auf Nicht-Linux-Systemen).
    use_ionice = _get_bool(config, "streamlink", "use_ionice", "USE_IONICE", "true")


    return {
        "storage_dir": storage_dir,
        "sleep_interval": sleep_interval,
        "filename_pattern": filename_pattern,
        "log_file": log_file,
        "client_id": client_id,
        "client_secret": client_secret,
        "user_token": user_token,
        "default_quality": default_quality,
        "streamlink_loglevel": streamlink_loglevel,
        "streamlink_retry": streamlink_retry,
        "webbrowser": webbrowser_enabled,
        "split_on_title_change": split_on_title_change,
        "title_check_interval": title_check_interval,
        "use_ionice": use_ionice,
        # True: mindestens eine Datei war nicht (ganz) lesbar, Einträge können fehlen
        "read_errors": read_errors,
        "config_obj": config

    }


def check_secrets_permissions():
    """
    Warnt, falls recorder.conf/conf.d Twitch-Credentials (client_secret/
    user_token) im Klartext enthält, aber für Andere oder eine fremde Gruppe
    lesbar ist (die eigene Dienstgruppe des Prozesses ist erlaubt).

    Prüft dazu bewusst über config_obj.has_option(), ob client_secret/
    user_token TATSÄCHLICH in einer Config-DATEI stehen - nicht nur, ob der
    aufgelöste Wert (cfg["client_secret"]/cfg["user_token"]) nicht leer ist,
    denn der kann auch über den Env-Fallback kommen (CLIENT_SECRET/
    TWITCH_CLIENT_SECRET/TWITCH_USER_TOKEN, z.B. via systemd-creds/
    LoadCredentialEncrypted= + EnvironmentFile=, siehe README). Ein reiner
    Wert-Check würde recorder.confs eigene Dateirechte fälschlich bemängeln,
    obwohl die Datei nach einer solchen Migration gar kein Secret mehr enthält
    und ihre Rechte damit irrelevant sind (derselbe Fehlalarm-Bug wie kürzlich
    in yt-uploads get_access_token(), nur mit anderer Ursache: dort kannte der
    Check keine ACLs, hier würde er die falsche Datei prüfen).

    Anders als bei yt-uploads selbst geschriebenen OAuth-Credentials wird hier
    nur gewarnt statt aktiv korrigiert: die Datei wird per (meist :ro-)
    Bind-Mount vom Host verwaltet, ein chmod von innen würde bei einem
    Read-Only-Mount ohnehin fehlschlagen und wäre außerdem host-seitig wieder
    verloren. Soll von Aufrufern nur nach einer tatsächlichen Config-Änderung
    aufgerufen werden (z.B. run_daemon()s Hash-Vergleich), nicht bei jedem
    Poll-Tick, um Log-Spam zu vermeiden.
    """
    cfg = load_config()
    config_obj = cfg["config_obj"]
    if not (config_obj.has_option("twitch", "client_secret") or config_obj.has_option("twitch", "user_token")):
        return

    config_files = []
    if CONFIG_FILE.is_file():
        config_files.append(CONFIG_FILE)
    config_files.extend(_conf_d_files())

    for f in config_files:
        try:
            st = f.stat()
        except OSError:
            continue
        mode = st.st_mode
        # Gruppen-Leserecht ist nur dann unbedenklich, wenn die Gruppe die
        # eigene Dienstgruppe ist (Paket-Standard root:tw-recorder 0640, siehe
        # debian/postinst.sh bzw. freebsd/build-pkg.py) - dann kann außer root
        # und dem Dienst selbst niemand die Datei lesen.
        group_readable = mode & stat.S_IRGRP and st.st_gid != os.getegid()
        if group_readable or mode & stat.S_IROTH:
            logger.warning(
                f"⚠️ {f} enthält Twitch-Zugangsdaten (client_secret/user_token) im Klartext "
                f"und ist für Gruppe/Andere lesbar (Modus {oct(stat.S_IMODE(mode))}). "
                "Empfehlung: `chown root:tw-recorder` + `chmod 640` (Bare-Metal) bzw. "
                "auf dem Host `chmod 600`, sofern der Mount das zulässt."
            )


@contextlib.contextmanager
def streamlink_extra_args(cfg: dict):
    """
    Liefert die zusätzlichen Streamlink-Argumente für einen Aufruf und gilt
    für die gesamte Laufzeit des damit gestarteten Prozesses.

    Der Twitch-User-Token steht dabei bewusst NICHT in der Kommandozeile
    (`--twitch-api-header Authorization=OAuth ...`): die ist über ps bzw.
    /proc/<pid>/cmdline für jeden lokalen User lesbar. Stattdessen landet der
    Header in einer per mkstemp angelegten Streamlink-Config-Datei (0600,
    zufälliger Name, O_EXCL - kein Vorab-Anlegen/Symlink durch Andere möglich),
    die per `--config` übergeben und nach dem with-Block wieder gelöscht wird.
    Unter systemd liegt sie zusätzlich im privaten /tmp des Dienstes
    (PrivateTmp=true). Nebeneffekt von `--config`: Streamlinks globale
    Standard-Config (~/.config/streamlink/config) wird dann nicht mehr
    geladen, die Plugin-Config (config.twitch) weiterhin.

    Lässt sich die Datei nicht anlegen (z.B. read-only /tmp), läuft Streamlink
    ohne Token weiter (Werbung wird dann nicht übersprungen) statt den Token
    doch wieder in die Kommandozeile zu schreiben.
    """
    args = []
    token_file = None
    token = cfg["user_token"]
    if token and ("\n" in token or "\r" in token):
        # Ein Zeilenumbruch würde in der Config-Datei eine weitere Streamlink-
        # Option einschleusen.
        logger.warning("⚠️ user_token enthält Zeilenumbrüche - wird ignoriert.")
        token = ""
    if token:
        try:
            fd, token_file = tempfile.mkstemp(prefix="tw-recorder-streamlink-", suffix=".conf")
            with os.fdopen(fd, "w") as f:
                f.write(f"twitch-api-header=Authorization=OAuth {token}\n")
            args.extend(["--config", token_file])
        except OSError as e:
            logger.warning(f"⚠️ Konnte Streamlink-Config für den Twitch-Token nicht anlegen ({e}) - Aufruf ohne Token.")
            if token_file:
                with contextlib.suppress(OSError):
                    os.unlink(token_file)
                token_file = None
    if not cfg["webbrowser"]:
        args.append("--webbrowser=False")
    try:
        yield args
    finally:
        if token_file:
            with contextlib.suppress(OSError):
                os.unlink(token_file)
