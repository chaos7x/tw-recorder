"""Twitch-Helix-API-Anbindung: App-Access-Token, Online-Check, Stream-Info."""

import http.client
import json
import logging
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from tw_recorder.config import streamlink_extra_args

logger = logging.getLogger(__name__)

# Alles, was ein gestörter oder abgebrochener API-Abruf auslösen kann:
# Netzwerkfehler (OSError inkl. URLError), mitten in der Antwort getrennte
# Verbindung (HTTPException, z.B. IncompleteRead - kein OSError!), kein
# gültiges JSON/UTF-8 (ValueError) oder JSON mit unerwartetem Aufbau.
API_ERRORS = (OSError, http.client.HTTPException, ValueError, LookupError, TypeError, AttributeError)

# Globale Variablen für Token-Caching
app_token = None
token_expires_at = 0
token_lock = threading.Lock()

# Verhindert wiederholte API-Anfragen und Warnungen bei einem vorübergehenden
# Ausfall des Twitch-Helix-Endpunkts.
api_unavailable_until = 0.0
api_warning_lock = threading.Lock()
# Ob der zuletzt bekannte Zustand "Ausfall" war - verhindert bei mehreren
# gleichzeitig geprüften Kanälen dieselbe "nicht erreichbar"-Warnung mehrfach
# hintereinander (alle Kanäle scheitern in derselben Sekunde am selben
# DNS-/Netzwerkfehler) und sorgt für genau eine "wieder erreichbar"-Meldung,
# sobald der erste Request nach dem Ausfall wieder erfolgreich war.
api_currently_down = False


def get_app_access_token(client_id: str, client_secret: str, force_refresh: bool = False) -> str | None:
    """Holt oder erneuert den Twitch OAuth2 App Access Token (Thread-sicher)."""
    global app_token, token_expires_at

    if not client_id or not client_secret:
        return None

    with token_lock:
        if app_token and time.time() < token_expires_at and not force_refresh:
            return app_token

        url = "https://id.twitch.tv/oauth2/token"
        params = urllib.parse.urlencode({
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "client_credentials"
        }).encode()

        req = urllib.request.Request(
            url, 
            data=params, 
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST"
        )

        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                data = json.loads(response.read().decode("utf-8"))
                app_token = data.get("access_token")
                token_expires_at = time.time() + data.get("expires_in", 3600) - 60
                return app_token
        except API_ERRORS as e:
            logger.warning(f"Fehler beim Twitch-Token-Abruf: {e}")
            app_token = None
            return None


def check_stream_online(url: str, cfg: dict, retry: bool = True) -> bool:
    """Prüft via Twitch Helix API, ob der Kanal live ist."""
    global api_unavailable_until, api_currently_down

    client_id = cfg["client_id"]
    client_secret = cfg["client_secret"]

    if "twitch.tv" in url and client_id and client_secret:
        channel = url.rstrip("/").split("/")[-1].lower()
        with api_warning_lock:
            api_available = time.monotonic() >= api_unavailable_until

        token = get_app_access_token(client_id, client_secret) if api_available else None

        if token:
            api_url = f"https://api.twitch.tv/helix/streams?user_login={urllib.parse.quote(channel, safe='')}"
            headers = {
                "Client-ID": client_id,
                "Authorization": f"Bearer {token}"
            }
            req = urllib.request.Request(api_url, headers=headers)

            try:
                with urllib.request.urlopen(req, timeout=5) as response:
                    data = json.loads(response.read().decode("utf-8"))
                    streams = data.get("data", [])
                    with api_warning_lock:
                        if api_currently_down:
                            api_currently_down = False
                            logger.info("✅ Twitch-API wieder erreichbar.")
                    return len(streams) > 0 and streams[0].get("type") == "live"
            except urllib.error.HTTPError as e:
                if e.code == 401 and retry:
                    get_app_access_token(client_id, client_secret, force_refresh=True)
                    return check_stream_online(url, cfg, retry=False)
                logger.warning(f"Twitch API HTTP-Fehler {e.code} für {channel}")
            except API_ERRORS as e:
                with api_warning_lock:
                    api_unavailable_until = time.monotonic() + 60
                    if not api_currently_down:
                        api_currently_down = True
                        logger.warning(
                            f"Twitch-API vorübergehend nicht erreichbar ({e}). "
                            "Verwende Streamlink-Fallback für 60 Sekunden."
                        )

    # Fallback für Plattformen außer Twitch oder fehlende Keys
    with streamlink_extra_args(cfg) as extra_args:
        proc = subprocess.run(
            ["streamlink", "--stream-url", *extra_args, url, "best"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False
        )
    return proc.returncode == 0


def get_stream_info(url: str, cfg: dict, retry: bool = True) -> dict | None:
    """
    Fragt via Twitch Helix API Titel/Kategorie des aktuell laufenden Streams ab.
    Wird für die Split-Erkennung bei Titel-/Kategorieänderung genutzt.

    Gibt bei Erfolg {"online": bool, "title": str, "category": str, "id": str}
    zurück (id = Twitch-Stream-ID, für den Skip des aktuellen Streams).
    Gibt None zurück, wenn keine Twitch-API-Zugangsdaten vorhanden sind, die
    Plattform kein Twitch ist, oder die API gerade nicht erreichbar ist.
    Verursacht nur 1 zusätzlichen Helix-API-Aufruf pro Aufruf (kostet 1 Punkt
    des 800-Punkte/Minute-Limits) - bei üblichen Prüfintervallen (>= 60s)
    vernachlässigbar.
    """
    global api_unavailable_until, api_currently_down

    client_id = cfg["client_id"]
    client_secret = cfg["client_secret"]

    if not ("twitch.tv" in url and client_id and client_secret):
        return None

    channel = url.rstrip("/").split("/")[-1].lower()
    with api_warning_lock:
        api_available = time.monotonic() >= api_unavailable_until

    token = get_app_access_token(client_id, client_secret) if api_available else None
    if not token:
        return None

    api_url = f"https://api.twitch.tv/helix/streams?user_login={urllib.parse.quote(channel, safe='')}"
    headers = {
        "Client-ID": client_id,
        "Authorization": f"Bearer {token}"
    }
    req = urllib.request.Request(api_url, headers=headers)

    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            data = json.loads(response.read().decode("utf-8"))
            streams = data.get("data", [])
            with api_warning_lock:
                if api_currently_down:
                    api_currently_down = False
                    logger.info("✅ Twitch-API wieder erreichbar.")
            if streams and streams[0].get("type") == "live":
                return {
                    "online": True,
                    "title": streams[0].get("title") or "",
                    "category": streams[0].get("game_name") or "",
                    "id": str(streams[0].get("id") or ""),
                }
            return {"online": False, "title": "", "category": "", "id": ""}
    except urllib.error.HTTPError as e:
        if e.code == 401 and retry:
            get_app_access_token(client_id, client_secret, force_refresh=True)
            return get_stream_info(url, cfg, retry=False)
        logger.warning(f"Twitch API HTTP-Fehler {e.code} für {channel} (Titel-Check)")
        return None
    except API_ERRORS as e:
        with api_warning_lock:
            api_unavailable_until = time.monotonic() + 60
            if not api_currently_down:
                api_currently_down = True
                logger.warning(
                    f"Twitch-API vorübergehend nicht erreichbar ({e}). "
                    "Titel-Split-Erkennung pausiert für 60 Sekunden."
                )
        return None
