"""
Tests für die Twitch-Helix-API-Anbindung: get_app_access_token,
check_stream_online, get_stream_info.

urllib.request.urlopen wird komplett gemockt (kein echter Netzwerk-Call).
Die globalen Token-/Verfügbarkeits-Variablen werden durch die autouse-Fixture
reset_twitch_globals in conftest.py vor jedem Test zurückgesetzt.
"""

import http.client
import json
import subprocess
import urllib.error

import pytest


class FakeHTTPResponse:
    """Minimales Double für das Objekt, das urllib.request.urlopen liefert."""

    def __init__(self, payload):
        self._data = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


TWITCH_CFG = {"client_id": "cid", "client_secret": "csecret"}


class TestGetAppAccessToken:
    def test_successful_fetch_returns_token(self, twitch_api, monkeypatch):
        monkeypatch.setattr(
            twitch_api.urllib.request, "urlopen",
            lambda req, timeout=5: FakeHTTPResponse({"access_token": "TOK1", "expires_in": 3600})
        )

        token = twitch_api.get_app_access_token("cid", "csecret")

        assert token == "TOK1"
        assert twitch_api.token_expires_at > 0

    def test_cached_token_is_reused_without_new_request(self, twitch_api, monkeypatch):
        monkeypatch.setattr(
            twitch_api.urllib.request, "urlopen",
            lambda req, timeout=5: FakeHTTPResponse({"access_token": "TOK1", "expires_in": 3600})
        )
        first = twitch_api.get_app_access_token("cid", "csecret")

        call_count = {"n": 0}

        def counting_urlopen(req, timeout=5):
            call_count["n"] += 1
            return FakeHTTPResponse({"access_token": "SHOULD_NOT_BE_USED", "expires_in": 3600})

        monkeypatch.setattr(twitch_api.urllib.request, "urlopen", counting_urlopen)
        second = twitch_api.get_app_access_token("cid", "csecret")

        assert second == first == "TOK1"
        assert call_count["n"] == 0

    def test_force_refresh_bypasses_cache(self, twitch_api, monkeypatch):
        monkeypatch.setattr(
            twitch_api.urllib.request, "urlopen",
            lambda req, timeout=5: FakeHTTPResponse({"access_token": "TOK1", "expires_in": 3600})
        )
        twitch_api.get_app_access_token("cid", "csecret")

        monkeypatch.setattr(
            twitch_api.urllib.request, "urlopen",
            lambda req, timeout=5: FakeHTTPResponse({"access_token": "TOK2", "expires_in": 3600})
        )
        refreshed = twitch_api.get_app_access_token("cid", "csecret", force_refresh=True)

        assert refreshed == "TOK2"

    def test_missing_credentials_returns_none_without_request(self, twitch_api, monkeypatch):
        def fail_if_called(*a, **k):
            raise AssertionError("urlopen sollte bei fehlenden Credentials nicht aufgerufen werden")

        monkeypatch.setattr(twitch_api.urllib.request, "urlopen", fail_if_called)

        assert twitch_api.get_app_access_token("", "") is None

    def test_network_error_returns_none(self, twitch_api, monkeypatch):
        def raise_url_error(req, timeout=5):
            raise urllib.error.URLError("connection refused")

        monkeypatch.setattr(twitch_api.urllib.request, "urlopen", raise_url_error)

        assert twitch_api.get_app_access_token("cid", "csecret") is None


class TestCheckStreamOnline:
    def test_returns_true_when_stream_is_live(self, twitch_api, monkeypatch):
        responses = iter([
            FakeHTTPResponse({"access_token": "TOK", "expires_in": 3600}),
            FakeHTTPResponse({"data": [{"type": "live"}]}),
        ])
        monkeypatch.setattr(twitch_api.urllib.request, "urlopen", lambda req, timeout=5: next(responses))

        assert twitch_api.check_stream_online("https://twitch.tv/foo", TWITCH_CFG) is True

    def test_returns_false_when_stream_is_offline(self, twitch_api, monkeypatch):
        responses = iter([
            FakeHTTPResponse({"access_token": "TOK", "expires_in": 3600}),
            FakeHTTPResponse({"data": []}),
        ])
        monkeypatch.setattr(twitch_api.urllib.request, "urlopen", lambda req, timeout=5: next(responses))

        assert twitch_api.check_stream_online("https://twitch.tv/foo", TWITCH_CFG) is False

    def test_401_triggers_token_refresh_and_retries(self, twitch_api, monkeypatch):
        call_log = []

        def urlopen_sequence(req, timeout=5):
            call_log.append(1)
            if len(call_log) == 1:
                return FakeHTTPResponse({"access_token": "TOK-OLD", "expires_in": 3600})
            if len(call_log) == 2:
                raise urllib.error.HTTPError(getattr(req, "full_url", "url"), 401, "unauthorized", {}, None)
            if len(call_log) == 3:
                return FakeHTTPResponse({"access_token": "TOK-NEW", "expires_in": 3600})
            return FakeHTTPResponse({"data": [{"type": "live"}]})

        monkeypatch.setattr(twitch_api.urllib.request, "urlopen", urlopen_sequence)

        result = twitch_api.check_stream_online("https://twitch.tv/foo", TWITCH_CFG)

        assert result is True
        assert len(call_log) == 4

    def test_falls_back_to_streamlink_cli_without_credentials(self, twitch_api, monkeypatch):
        cfg_no_creds = {"client_id": "", "client_secret": "", "user_token": "", "webbrowser": False}

        monkeypatch.setattr(
            twitch_api.subprocess, "run",
            lambda *a, **k: type("Result", (), {"returncode": 0})()
        )

        assert twitch_api.check_stream_online("https://twitch.tv/foo", cfg_no_creds) is True

    def test_channel_is_url_encoded_in_query_string(self, twitch_api, monkeypatch):
        """
        channel landet unescaped als f-string direkt in der Query - ohne
        urllib.parse.quote() könnten Sonderzeichen (z.B. aus einer verunglückten
        Config-URL) die Query verfälschen oder zusätzliche Parameter einschleusen.
        """
        captured = {}
        responses = iter([
            FakeHTTPResponse({"access_token": "TOK", "expires_in": 3600}),
            FakeHTTPResponse({"data": []}),
        ])

        def urlopen_capture(req, timeout=5):
            captured["url"] = req.full_url
            return next(responses)

        monkeypatch.setattr(twitch_api.urllib.request, "urlopen", urlopen_capture)

        twitch_api.check_stream_online("https://twitch.tv/foo bar&baz", TWITCH_CFG)

        assert "user_login=foo%20bar%26baz" in captured["url"]

    def test_api_unavailable_after_generic_error_sets_cooldown(self, twitch_api, monkeypatch):
        """
        Der Cooldown (api_unavailable_until) wird nur gesetzt, wenn der
        Streams-Request selbst fehlschlägt - nicht, wenn schon der Token-Request
        scheitert (der hat eine eigene, unabhängige Fehlerbehandlung ohne
        Cooldown-Kopplung). Token-Request muss hier also erfolgreich sein.
        """
        cfg = {**TWITCH_CFG, "user_token": "", "webbrowser": False}
        call_log = []

        def urlopen_sequence(req, timeout=5):
            call_log.append(1)
            if len(call_log) == 1:
                return FakeHTTPResponse({"access_token": "TOK", "expires_in": 3600})
            raise urllib.error.URLError("timeout")

        monkeypatch.setattr(twitch_api.urllib.request, "urlopen", urlopen_sequence)
        monkeypatch.setattr(
            twitch_api.subprocess, "run",
            lambda *a, **k: type("Result", (), {"returncode": 1})()
        )

        twitch_api.check_stream_online("https://twitch.tv/foo", cfg)

        assert twitch_api.api_unavailable_until > twitch_api.time.monotonic()

    def test_recovery_message_logged_after_outage(self, twitch_api, monkeypatch, caplog):
        """Nach einem Ausfall muss der nächste erfolgreiche Request eine Recovery-Meldung loggen."""
        cfg = {**TWITCH_CFG, "user_token": "", "webbrowser": False}
        call_log = []

        def urlopen_sequence(req, timeout=5):
            call_log.append(1)
            if len(call_log) == 1:
                return FakeHTTPResponse({"access_token": "TOK", "expires_in": 3600})
            if len(call_log) == 2:
                raise urllib.error.URLError("timeout")
            return FakeHTTPResponse({"data": []})

        monkeypatch.setattr(twitch_api.urllib.request, "urlopen", urlopen_sequence)
        monkeypatch.setattr(
            twitch_api.subprocess, "run",
            lambda *a, **k: type("Result", (), {"returncode": 1})()
        )

        with caplog.at_level("INFO"):
            # 1. Aufruf: Streams-Request scheitert -> markiert Ausfall
            twitch_api.check_stream_online("https://twitch.tv/foo", cfg)
            assert twitch_api.api_currently_down is True

            # Cooldown manuell ablaufen lassen, damit der 2. Aufruf den Streams-Request
            # tatsächlich erneut versucht statt still den Streamlink-Fallback zu nehmen.
            twitch_api.api_unavailable_until = 0.0

            # 2. Aufruf: Streams-Request klappt wieder -> Recovery-Meldung
            twitch_api.check_stream_online("https://twitch.tv/foo", cfg)

        assert twitch_api.api_currently_down is False
        assert any("wieder erreichbar" in r.message for r in caplog.records)

    def test_second_channel_does_not_repeat_down_warning(self, twitch_api, monkeypatch, caplog):
        """
        Simuliert zwei Kanäle, die in derselben Ausfall-Phase geprüft werden -
        die "nicht erreichbar"-Warnung darf nur beim ersten Fehlschlag erscheinen,
        nicht bei jedem weiteren Kanal, der auf denselben (bereits bekannten)
        Ausfall trifft.
        """
        cfg = {**TWITCH_CFG, "user_token": "", "webbrowser": False}

        def always_fail(req, timeout=5):
            if "oauth2/token" in req.full_url:
                return FakeHTTPResponse({"access_token": "TOK", "expires_in": 3600})
            raise urllib.error.URLError("timeout")

        monkeypatch.setattr(twitch_api.urllib.request, "urlopen", always_fail)
        monkeypatch.setattr(
            twitch_api.subprocess, "run",
            lambda *a, **k: type("Result", (), {"returncode": 1})()
        )

        with caplog.at_level("WARNING"):
            twitch_api.check_stream_online("https://twitch.tv/channel_a", cfg)
            # Simuliert einen zweiten Kanal, der (z.B. in einem parallelen Thread)
            # zum selben Zeitpunkt auf denselben, bereits erkannten Ausfall trifft:
            # api_unavailable_until wird zurückgesetzt, um das ohne echte
            # Nebenläufigkeit nachzustellen - api_currently_down bleibt bewusst
            # stehen und muss die Warnung trotzdem unterdrücken.
            twitch_api.api_unavailable_until = 0.0
            twitch_api.check_stream_online("https://twitch.tv/channel_b", cfg)

        down_warnings = [r for r in caplog.records if "nicht erreichbar" in r.message]
        assert len(down_warnings) == 1


class TestGetStreamInfo:
    def test_returns_title_and_category_when_live(self, twitch_api, monkeypatch):
        responses = iter([
            FakeHTTPResponse({"access_token": "TOK", "expires_in": 3600}),
            FakeHTTPResponse({"data": [{"type": "live", "id": "4711", "title": "Cool Stream", "game_name": "Just Chatting"}]}),
        ])
        monkeypatch.setattr(twitch_api.urllib.request, "urlopen", lambda req, timeout=5: next(responses))

        info = twitch_api.get_stream_info("https://twitch.tv/foo", TWITCH_CFG)

        assert info == {"online": True, "title": "Cool Stream", "category": "Just Chatting", "id": "4711"}

    def test_returns_offline_dict_when_not_live(self, twitch_api, monkeypatch):
        responses = iter([
            FakeHTTPResponse({"access_token": "TOK", "expires_in": 3600}),
            FakeHTTPResponse({"data": []}),
        ])
        monkeypatch.setattr(twitch_api.urllib.request, "urlopen", lambda req, timeout=5: next(responses))

        info = twitch_api.get_stream_info("https://twitch.tv/foo", TWITCH_CFG)

        assert info == {"online": False, "title": "", "category": "", "id": ""}

    def test_returns_none_without_credentials(self, twitch_api):
        cfg_no_creds = {"client_id": "", "client_secret": ""}
        assert twitch_api.get_stream_info("https://twitch.tv/foo", cfg_no_creds) is None

    def test_returns_none_for_non_twitch_url(self, twitch_api):
        assert twitch_api.get_stream_info("https://youtube.com/foo", TWITCH_CFG) is None

    def test_channel_is_url_encoded_in_query_string(self, twitch_api, monkeypatch):
        captured = {}
        responses = iter([
            FakeHTTPResponse({"access_token": "TOK", "expires_in": 3600}),
            FakeHTTPResponse({"data": []}),
        ])

        def urlopen_capture(req, timeout=5):
            captured["url"] = req.full_url
            return next(responses)

        monkeypatch.setattr(twitch_api.urllib.request, "urlopen", urlopen_capture)

        twitch_api.get_stream_info("https://twitch.tv/foo bar&baz", TWITCH_CFG)

        assert "user_login=foo%20bar%26baz" in captured["url"]


class BrokenResponse:
    """Antwort, die beim Lesen abbricht (Exception) oder unerwarteten Inhalt liefert (bytes)."""

    def __init__(self, content):
        self.content = content

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        if isinstance(self.content, Exception):
            raise self.content
        return self.content


@pytest.mark.parametrize("content", [
    http.client.IncompleteRead(b'{"data"'),  # Verbindung mitten in der Antwort getrennt
    b"\xff\xfe",
    b'{"data": null}',
    b"[]",
    b'{"data": ["x"]}',
], ids=["IncompleteRead", "kein-UTF-8", "data-null", "Liste", "falscher-Eintrag"])
class TestBrokenResponses:
    """
    Solche Antworten warfen Exceptions bis in record_loop(): der Kanal-Thread
    starb, bei der Titelabfrage mitten in einer laufenden Aufnahme.
    """

    CFG = {"client_id": "id", "client_secret": "secret", "user_token": "", "webbrowser": True}

    def _patch(self, twitch_api, monkeypatch, content):
        monkeypatch.setattr(twitch_api.urllib.request, "urlopen", lambda *a, **k: BrokenResponse(content))

    def test_stream_info_reports_nothing_online(self, twitch_api, monkeypatch, content):
        monkeypatch.setattr(twitch_api, "get_app_access_token", lambda *a, **k: "token")
        self._patch(twitch_api, monkeypatch, content)
        info = twitch_api.get_stream_info("https://twitch.tv/chan", self.CFG)
        assert info is None or info["online"] is False


    def test_online_check_uses_streamlink_fallback(self, twitch_api, monkeypatch, content):
        monkeypatch.setattr(twitch_api, "get_app_access_token", lambda *a, **k: "token")
        self._patch(twitch_api, monkeypatch, content)
        monkeypatch.setattr(twitch_api.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0))
        assert twitch_api.check_stream_online("https://twitch.tv/chan", self.CFG) is True

    def test_token_request_returns_none(self, twitch_api, monkeypatch, content):
        self._patch(twitch_api, monkeypatch, content)
        assert twitch_api.get_app_access_token("id", "secret") is None
