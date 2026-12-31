"""
Tests für get_config_files_state, get_config_hash, load_config (config.py),
parse_streamers (daemon.py) und streamlink_extra_args (config.py).
"""

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest


def _write_main_config(tmp_path, content):
    path = tmp_path / "recorder.conf"
    path.write_text(content, encoding="utf-8")
    return path


class TestConfigHashing:
    def test_hash_changes_when_file_content_changes(self, config, tmp_path, monkeypatch):
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        main_conf = _write_main_config(tmp_path, "[general]\nstorage_dir = /storage\n")

        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)

        hash_before, _ = config.get_config_hash()

        main_conf.write_text(main_conf.read_text() + "\nsleep_interval = 30\n")
        hash_after, _ = config.get_config_hash()

        assert hash_before != hash_after

    def test_hash_stable_without_changes(self, config, tmp_path, monkeypatch):
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        main_conf = _write_main_config(tmp_path, "[general]\nstorage_dir = /storage\n")

        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)

        hash1, _ = config.get_config_hash()
        hash2, _ = config.get_config_hash()

        assert hash1 == hash2

    def test_conf_d_files_included_in_state(self, config, tmp_path, monkeypatch):
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        main_conf = _write_main_config(tmp_path, "[general]\nstorage_dir = /storage\n")
        (conf_d / "extra.conf").write_text("[channels]\nfoo = best\n", encoding="utf-8")

        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)

        state = config.get_config_files_state()
        names = {p.name for p in state.keys()}

        assert names == {"recorder.conf", "extra.conf"}

    def test_missing_config_files_yield_empty_state(self, config, tmp_path, monkeypatch):
        monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "does-not-exist.conf")
        monkeypatch.setattr(config, "CONF_D_DIR", tmp_path / "does-not-exist-dir")

        assert config.get_config_files_state() == {}


class TestLoadConfig:
    def test_reads_general_settings(self, config, tmp_path, monkeypatch):
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        main_conf = _write_main_config(tmp_path, (
            "[general]\n"
            "storage_dir = /custom-storage\n"
            "sleep_interval = 42\n"
        ))
        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)

        cfg = config.load_config()

        assert cfg["storage_dir"] == Path("/custom-storage")
        assert cfg["sleep_interval"] == 42

    def test_falls_back_to_defaults_without_config_file(self, config, tmp_path, monkeypatch):
        monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "missing.conf")
        monkeypatch.setattr(config, "CONF_D_DIR", tmp_path / "missing-dir")
        monkeypatch.delenv("STORAGE_DIR", raising=False)
        monkeypatch.delenv("SLEEP_INTERVAL", raising=False)

        cfg = config.load_config()

        assert cfg["storage_dir"] == Path("/srv/media-pipeline/recordings")
        assert cfg["sleep_interval"] == 15

    @pytest.mark.parametrize(("section", "line", "key", "expected"), [
        ("general", "sleep_interval = 15s", "sleep_interval", 15),
        ("general", "sleep_interval = 0", "sleep_interval", 15),
        ("general", "sleep_interval = -5", "sleep_interval", 15),
        ("general", "sleep_interval", "sleep_interval", 15),
        ("general", "storage_dir =", "storage_dir", Path("/srv/media-pipeline/recordings")),
        ("general", "storage_dir", "storage_dir", Path("/srv/media-pipeline/recordings")),
        ("general", "filename_pattern =", "filename_pattern", "{time:%Y-%m-%d_%H-%M}_{channel}_{title}.mkv"),
        ("general", "log_file", "log_file", ""),
        ("twitch", "client_id", "client_id", ""),
        ("twitch", "user_token", "user_token", ""),
        ("streamlink", "retry = viel", "streamlink_retry", 30),
        ("streamlink", "title_check_interval = 1,5", "title_check_interval", 90),
        ("streamlink", "use_ionice = ja", "use_ionice", True),
        ("streamlink", "webbrowser", "webbrowser", False),
        ("streamlink", "loglevel =", "streamlink_loglevel", "info"),
    ])
    def test_invalid_or_empty_value_uses_default_instead_of_crashing(
        self, config, tmp_path, monkeypatch, section, line, key, expected
    ):
        """load_config() läuft auch beim Hot-Reload: ein Tippfehler beendete den Dämon samt laufender Aufnahmen."""
        main_conf = _write_main_config(tmp_path, f"[{section}]\n{line}\n")
        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", tmp_path / "missing-dir")

        assert config.load_config()[key] == expected

    def test_empty_env_value_uses_default(self, config, tmp_path, monkeypatch):
        """SLEEP_INTERVAL= in einer .env"""
        monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "missing.conf")
        monkeypatch.setattr(config, "CONF_D_DIR", tmp_path / "missing-dir")
        monkeypatch.setenv("SLEEP_INTERVAL", "")

        assert config.load_config()["sleep_interval"] == 15

    def test_conf_d_overrides_main_config(self, config, tmp_path, monkeypatch):

        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        main_conf = _write_main_config(tmp_path, "[general]\nsleep_interval = 15\n")
        (conf_d / "override.conf").write_text("[general]\nsleep_interval = 99\n", encoding="utf-8")

        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)

        cfg = config.load_config()

        assert cfg["sleep_interval"] == 99

    def test_broken_conf_d_file_does_not_block_later_conf_d_files(self, config, tmp_path, monkeypatch):
        """
        Regression: config.read() mit der GESAMTEN Dateiliste auf einmal
        bricht beim ersten Parse-Fehler komplett ab - jede danach folgende
        Datei (auch gültige!) wurde dadurch stillschweigend nie gelesen.
        Alphabetisch sortiert landet die kaputte Datei zwischen zwei gültigen.
        """
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        main_conf = _write_main_config(tmp_path, "[channels]\nmainchannel = best\n")
        (conf_d / "10-good.conf").write_text("[channels]\ngoodchannel = 720p\n", encoding="utf-8")
        (conf_d / "20-broken.conf").write_text("this is not valid ini at all !!! ===\n", encoding="utf-8")
        (conf_d / "30-more.conf").write_text("[channels]\nmorechannel = worst\n", encoding="utf-8")

        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)

        cfg = config.load_config()

        assert cfg["config_obj"].has_option("channels", "mainchannel")
        assert cfg["config_obj"].has_option("channels", "goodchannel")
        assert cfg["config_obj"].has_option("channels", "morechannel")

    def test_unreadable_conf_d_file_is_skipped_with_a_warning(self, config, tmp_path, monkeypatch, caplog):
        """
        Regression: config.read(f, ...) laesst configparser die Datei selbst
        oeffnen - ein dabei auftretender OSError (z.B. Permission denied,
        real reproduziert: eine conf.d-Datei gehoerte einem persoenlichen
        User statt der erwarteten Gruppe) wird von ConfigParser.read()
        INTERN abgefangen und NIE an aufrufenden Code durchgereicht. Die
        Datei wurde dadurch komplett kommentarlos ignoriert, ohne jede
        Log-Warnung. Fix: die Datei selbst oeffnen (config.read_file()),
        damit ein Berechtigungsfehler in unser eigenes except laeuft.
        """
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        main_conf = _write_main_config(tmp_path, "[channels]\nmainchannel = best\n")
        unreadable = conf_d / "secret.conf"
        unreadable.write_text("[channels]\nsecretchannel = best\n", encoding="utf-8")

        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)

        real_open = open

        def fake_open(path, *args, **kwargs):
            if str(path) == str(unreadable):
                raise PermissionError(13, "Permission denied", str(unreadable))
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr(config, "open", fake_open, raising=False)

        with caplog.at_level("WARNING"):
            cfg = config.load_config()

        assert cfg["config_obj"].has_option("channels", "mainchannel")
        assert not cfg["config_obj"].has_option("channels", "secretchannel")
        assert "secret.conf" in caplog.text


class TestLoadTwitchCredentialsFile:
    """
    Analog zu yt-uploads CREDENTIALS_FILE: ein einzelner, frei konfigurierbarer
    Pfad (TWITCH_CREDENTIALS_FILE) statt einer $CREDENTIALS_DIRECTORY-
    spezifischen Sonderlogik. Regression, die zu diesem Design führte:
    EnvironmentFile=%d/twitch-secrets (der zunächst dokumentierte Ansatz für
    systemd-creds) hat sich real als unzuverlässig erwiesen - der
    %d-Specifier wurde nicht wie erwartet aufgelöst, der Dienst geriet in eine
    Restart-Crashloop ("Failed to load environment files"). Environment=
    TWITCH_CREDENTIALS_FILE=%d/twitch-secrets (ein einzelner Wert statt einer
    bulk-eingelesenen Datei) funktioniert dagegen zuverlässig.
    """

    def test_empty_dict_if_env_var_not_set(self, config, monkeypatch):
        monkeypatch.delenv("TWITCH_CREDENTIALS_FILE", raising=False)
        assert config._load_twitch_credentials_file() == {}

    def test_empty_dict_if_file_missing(self, config, monkeypatch, tmp_path):
        monkeypatch.setenv("TWITCH_CREDENTIALS_FILE", str(tmp_path / "nope"))
        assert config._load_twitch_credentials_file() == {}

    def test_empty_dict_if_file_is_not_text(self, config, monkeypatch, tmp_path):
        """z.B. versehentlich eine Binärdatei angegeben - UnicodeDecodeError beendete den Dämon."""
        cred_file = tmp_path / "twitch-secrets"
        cred_file.write_bytes(b"CLIENT_ID=\xff\xfe")
        monkeypatch.setenv("TWITCH_CREDENTIALS_FILE", str(cred_file))
        assert config._load_twitch_credentials_file() == {}

    def test_parses_key_value_pairs_with_quotes_stripped(
self, config, monkeypatch, tmp_path):
        cred_file = tmp_path / "twitch-secrets"
        cred_file.write_text(
            'CLIENT_ID="my_client_id"\nCLIENT_SECRET="my_secret"\nTWITCH_USER_TOKEN=my_token\n',
            encoding="utf-8"
        )
        monkeypatch.setenv("TWITCH_CREDENTIALS_FILE", str(cred_file))

        result = config._load_twitch_credentials_file()

        assert result == {
            "CLIENT_ID": "my_client_id",
            "CLIENT_SECRET": "my_secret",
            "TWITCH_USER_TOKEN": "my_token",
        }

    def test_ignores_blank_lines_and_comments(self, config, monkeypatch, tmp_path):
        cred_file = tmp_path / "twitch-secrets"
        cred_file.write_text("\n# comment\nCLIENT_SECRET=abc\n\n", encoding="utf-8")
        monkeypatch.setenv("TWITCH_CREDENTIALS_FILE", str(cred_file))

        assert config._load_twitch_credentials_file() == {"CLIENT_SECRET": "abc"}


class TestLoadConfigTwitchCredentials:
    def test_credentials_file_used_when_config_file_lacks_option(self, config, tmp_path, monkeypatch):
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        main_conf = _write_main_config(tmp_path, "[general]\nstorage_dir = /storage\n")
        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)

        cred_file = tmp_path / "twitch-secrets"
        cred_file.write_text("CLIENT_SECRET=from_systemd\n", encoding="utf-8")
        monkeypatch.setenv("TWITCH_CREDENTIALS_FILE", str(cred_file))
        monkeypatch.delenv("CLIENT_SECRET", raising=False)

        cfg = config.load_config()

        assert cfg["client_secret"] == "from_systemd"

    def test_config_file_still_wins_over_credentials_file(self, config, tmp_path, monkeypatch):
        """Deckt sich mit dem in der README dokumentierten Fallback-Verhalten von config.get(fallback=)."""
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        main_conf = _write_main_config(tmp_path, "[twitch]\nclient_secret = from_file\n")
        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)

        cred_file = tmp_path / "twitch-secrets"
        cred_file.write_text("CLIENT_SECRET=from_systemd\n", encoding="utf-8")
        monkeypatch.setenv("TWITCH_CREDENTIALS_FILE", str(cred_file))

        cfg = config.load_config()

        assert cfg["client_secret"] == "from_file"


class TestParseStreamers:
    """parse_streamers() lebt in daemon.py, ruft intern aber config.load_config()
    auf - CONFIG_FILE/CONF_D_DIR müssen daher weiterhin auf dem config-Modul
    gepatcht werden, nicht auf daemon."""

    def test_strips_common_twitch_prefixes(self, daemon, config, tmp_path, monkeypatch):
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        main_conf = _write_main_config(tmp_path, (
            "[channels]\n"
            "plainname = best\n"
            "https://www.twitch.tv/WithHttpsWww/ = 720p\n"
            "twitch.tv/NoScheme = worst\n"
        ))
        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)

        streamers = daemon.parse_streamers()

        assert streamers == {
            "https://twitch.tv/plainname": "best",
            "https://twitch.tv/WithHttpsWww": "720p",
            "https://twitch.tv/NoScheme": "worst",
        }

    def test_defaults_to_best_quality_when_empty(self, daemon, config, tmp_path, monkeypatch):
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        main_conf = _write_main_config(tmp_path, "[channels]\nsomechannel =\n")
        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)

        streamers = daemon.parse_streamers()

        assert streamers == {"https://twitch.tv/somechannel": "best"}

    def test_defaults_to_best_quality_when_no_equals_sign_at_all(self, daemon, config, tmp_path, monkeypatch):
        """
        Regression: eine Zeile ganz ohne "= wert" (z.B. vergessenes "= best")
        liefert dank allow_no_value=True einen quality-Wert von None statt
        eines leeren Strings - .strip() darauf crashte vorher mit
        AttributeError und riss den ganzen Dämon mit runter.
        """
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        main_conf = _write_main_config(tmp_path, "[channels]\nsomechannel\n")
        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)

        streamers = daemon.parse_streamers()

        assert streamers == {"https://twitch.tv/somechannel": "best"}

    def test_channel_without_quality_uses_stream_quality(self, daemon, config, tmp_path, monkeypatch):
        """[streamlink] stream_quality ist als Standard-Qualität dokumentiert, wurde aber nie benutzt."""
        main_conf = _write_main_config(tmp_path, "[streamlink]\nstream_quality = 720p\n[channels]\na\nb =\nc = worst\n")
        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", tmp_path / "missing-dir")

        assert daemon.parse_streamers() == {
            "https://twitch.tv/a": "720p", "https://twitch.tv/b": "720p", "https://twitch.tv/c": "worst",
        }

    def test_inaccessible_conf_d_counts_as_read_error(self, config, tmp_path, monkeypatch):
        """Kanäle aus einem gesperrten conf.d sind nicht entfernt worden (siehe sync_processes())."""
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        monkeypatch.setattr(config, "CONFIG_FILE", _write_main_config(tmp_path, "[channels]\na\n"))
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)
        assert config.load_config()["read_errors"] is False
        monkeypatch.setattr(config.os, "access", lambda *a: False)
        assert config.load_config()["read_errors"] is True

    def test_no_channels_section_returns_empty_dict(

self, daemon, config, tmp_path, monkeypatch):
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        main_conf = _write_main_config(tmp_path, "[general]\nstorage_dir = /storage\n")
        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)

        assert daemon.parse_streamers() == {}


class TestCheckSecretsPermissions:
    def test_warns_when_secrets_present_and_file_group_readable(self, config, tmp_path, monkeypatch, caplog):
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        main_conf = _write_main_config(tmp_path, "[twitch]\nclient_secret = supersecret\n")
        main_conf.chmod(0o640)

        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)
        # Datei gehoert einer fremden Gruppe, nicht der des Prozesses
        monkeypatch.setattr(config.os, "getegid", lambda: main_conf.stat().st_gid + 1)

        with caplog.at_level("WARNING"):
            config.check_secrets_permissions()

        assert any("lesbar" in r.message for r in caplog.records)

    def test_no_warning_when_group_readable_by_own_service_group(self, config, tmp_path, monkeypatch, caplog):
        """Paket-Standard root:tw-recorder 0640: nur root und der Dienst selbst koennen lesen."""
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        main_conf = _write_main_config(tmp_path, "[twitch]\nclient_secret = supersecret\n")
        main_conf.chmod(0o640)

        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)
        monkeypatch.setattr(config.os, "getegid", lambda: main_conf.stat().st_gid)

        with caplog.at_level("WARNING"):
            config.check_secrets_permissions()

        assert caplog.records == []

    def test_warns_when_world_readable_even_with_own_group(self, config, tmp_path, monkeypatch, caplog):
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        main_conf = _write_main_config(tmp_path, "[twitch]\nclient_secret = supersecret\n")
        main_conf.chmod(0o644)

        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)
        monkeypatch.setattr(config.os, "getegid", lambda: main_conf.stat().st_gid)

        with caplog.at_level("WARNING"):
            config.check_secrets_permissions()

        assert any("lesbar" in r.message for r in caplog.records)

    def test_no_warning_when_file_owner_only(self, config, tmp_path, monkeypatch, caplog):
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        main_conf = _write_main_config(tmp_path, "[twitch]\nuser_token = abc123\n")
        main_conf.chmod(0o600)

        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)

        with caplog.at_level("WARNING"):
            config.check_secrets_permissions()

        assert caplog.records == []

    def test_no_warning_when_no_secrets_configured(self, config, tmp_path, monkeypatch, caplog):
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        main_conf = _write_main_config(tmp_path, "[general]\nstorage_dir = /storage\n")
        main_conf.chmod(0o644)

        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)

        with caplog.at_level("WARNING"):
            config.check_secrets_permissions()

        assert caplog.records == []

    def test_no_warning_when_secret_comes_only_from_env(self, config, tmp_path, monkeypatch, caplog):
        """
        Regression: cfg["client_secret"] ist auch dann nicht leer, wenn der
        Wert nur ueber den Env-Fallback kommt (z.B. systemd-creds +
        EnvironmentFile=, siehe README) - recorder.conf enthaelt dann gar
        kein Secret, ihre Dateirechte sind irrelevant und duerfen keine
        Warnung ausloesen, obwohl die Datei group/other-lesbar ist.
        """
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        main_conf = _write_main_config(tmp_path, "[general]\nstorage_dir = /storage\n")
        main_conf.chmod(0o644)

        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)
        monkeypatch.setenv("CLIENT_SECRET", "supersecret-from-env")

        with caplog.at_level("WARNING"):
            config.check_secrets_permissions()

        assert caplog.records == []

    def test_still_warns_when_secret_in_file_even_if_env_also_set(self, config, tmp_path, monkeypatch, caplog):
        """Die Datei-Praesenz entscheidet, nicht ob zusaetzlich auch ein Env-Wert existiert."""
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        main_conf = _write_main_config(tmp_path, "[twitch]\nclient_secret = supersecret\n")
        main_conf.chmod(0o644)

        monkeypatch.setattr(config, "CONFIG_FILE", main_conf)
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)
        monkeypatch.setenv("CLIENT_SECRET", "another-secret-from-env")

        with caplog.at_level("WARNING"):
            config.check_secrets_permissions()

        assert any("lesbar" in r.message for r in caplog.records)


class TestStreamlinkExtraArgs:
    def test_no_token_no_webbrowser(self, config):
        with config.streamlink_extra_args({"user_token": "", "webbrowser": False}) as args:
            assert args == ["--webbrowser=False"]

    def test_token_not_on_command_line(self, config):
        with config.streamlink_extra_args({"user_token": "abc123", "webbrowser": True}) as args:
            assert "abc123" not in " ".join(args)
            assert args[0] == "--config"
            token_file = Path(args[1])
            assert token_file.read_text() == "twitch-api-header=Authorization=OAuth abc123\n"
            assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
        assert not token_file.exists()

    def test_with_token_and_webbrowser_disabled(self, config):
        with config.streamlink_extra_args({"user_token": "abc123", "webbrowser": False}) as args:
            assert args[0] == "--config"
            assert args[2:] == ["--webbrowser=False"]

    def test_token_file_removed_on_exception(self, config):
        with pytest.raises(RuntimeError), config.streamlink_extra_args({"user_token": "abc123", "webbrowser": True}) as args:
            token_file = Path(args[1])
            raise RuntimeError
        assert not token_file.exists()

    def test_token_with_newline_is_ignored(self, config, caplog):
        with caplog.at_level("WARNING"), config.streamlink_extra_args({"user_token": "abc\nretry 0", "webbrowser": True}) as args:
            assert args == []
        assert any("Zeilenumbr" in r.message for r in caplog.records)

    def test_unwritable_tempdir_falls_back_without_token(self, config, monkeypatch, caplog):
        def boom(*a, **kw):
            raise OSError("read-only")
        monkeypatch.setattr(config.tempfile, "mkstemp", boom)
        with caplog.at_level("WARNING"), config.streamlink_extra_args({"user_token": "abc123", "webbrowser": False}) as args:
            assert args == ["--webbrowser=False"]
        assert any("ohne Token" in r.message for r in caplog.records)


class TestConfDFiles:
    def test_unreadable_conf_d_warns_once_and_is_skipped(self, config, tmp_path, monkeypatch, caplog):
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        (conf_d / "a.conf").write_text("[x]\n")
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)
        monkeypatch.setattr(config, "_conf_d_warned", False)
        monkeypatch.setattr(config.os, "access", lambda *a, **k: False)

        with caplog.at_level("WARNING"):
            assert config._conf_d_files() == []
            assert config._conf_d_files() == []

        assert len([r for r in caplog.records if "nicht lesbar" in r.message]) == 1

    def test_readable_conf_d_returns_sorted_files(self, config, tmp_path, monkeypatch):
        conf_d = tmp_path / "conf.d"
        conf_d.mkdir()
        (conf_d / "b.conf").write_text("[x]\n")
        (conf_d / "a.conf").write_text("[x]\n")
        (conf_d / "ignored.txt").write_text("")
        monkeypatch.setattr(config, "CONF_D_DIR", conf_d)

        assert [f.name for f in config._conf_d_files()] == ["a.conf", "b.conf"]


@pytest.mark.parametrize("value", ["", "60s"])
def test_invalid_health_stale_seconds_does_not_break_start(value):
    """Der Wert wird beim Import gelesen: ein Tippfehler verhinderte jeden Aufruf, auch --version."""
    env = os.environ | {"HEALTH_STALE_SECONDS": value, "PYTHONPATH": str(Path(__file__).parent.parent / "src")}
    result = subprocess.run([sys.executable, "-c", "from tw_recorder import config; print(config.HEALTH_STALE_SECONDS)"],
                            env=env, capture_output=True, text=True, check=False)
    assert result.stdout.strip() == "60"
