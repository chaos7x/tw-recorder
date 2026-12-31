"""Tests für daemon.py: Kanal-Threads bei Config-Änderungen (sync_processes())."""

import pytest


@pytest.fixture
def conf(daemon, config, tmp_path, monkeypatch):
    """recorder.conf im Testverzeichnis; Kanal-Threads warten nur auf ihr Stop-Signal."""
    path = tmp_path / "recorder.conf"
    monkeypatch.setattr(config, "CONFIG_FILE", path)
    monkeypatch.setattr(config, "CONF_D_DIR", tmp_path / "conf.d")
    monkeypatch.setattr(daemon, "running_threads", {})
    monkeypatch.setattr(daemon, "record_loop", lambda url, quality, stop_event: stop_event.wait(10))
    yield path
    for thread, stop_event in daemon.running_threads.values():
        stop_event.set()
        thread.join(1)


class TestSyncProcesses:
    def test_removed_channel_is_stopped(self, daemon, conf):
        conf.write_text("[channels]\na = best\nb = best\n", encoding="utf-8")
        daemon.sync_processes()
        _, stop_b = daemon.running_threads["https://twitch.tv/b"]

        conf.write_text("[channels]\na = best\n", encoding="utf-8")
        daemon.sync_processes()

        assert stop_b.is_set()
        assert list(daemon.running_threads) == ["https://twitch.tv/a"]

    @pytest.mark.parametrize("broken", [
        "[channels]\na = best\na = 720p\nb = best\n",  # doppelter Eintrag: Rest der Datei wird nicht gelesen
        "a = best\nb = best\n",                        # Abschnittszeile fehlt
        b"[channels]\n# \xfc\na = best\nb = best\n",   # nicht UTF-8 (Latin-1-Umlaut)
    ])
    def test_unreadable_config_does_not_stop_running_recordings(self, daemon, conf, broken):
        """Bei einem Lesefehler fehlen Kanäle nur scheinbar - ihre laufende Aufnahme wurde trotzdem beendet."""
        conf.write_text("[channels]\na = best\nb = best\n", encoding="utf-8")
        daemon.sync_processes()

        conf.write_bytes(broken if isinstance(broken, bytes) else broken.encode())
        daemon.sync_processes()

        assert set(daemon.running_threads) == {"https://twitch.tv/a", "https://twitch.tv/b"}
        assert not any(stop.is_set() for _, stop in daemon.running_threads.values())

    def test_changed_quality_applies_to_next_recording(self, daemon, recorder, conf, tmp_path, monkeypatch):
        """Eine geänderte Qualität wirkte erst nach einem Dienst-Neustart, trotz Hot-Reload."""
        import threading

        conf.write_text(f"[general]\nstorage_dir = {tmp_path}\n[channels]\na = best\n", encoding="utf-8")
        daemon.sync_processes()
        thread, _ = daemon.running_threads["https://twitch.tv/a"]
        conf.write_text(f"[general]\nstorage_dir = {tmp_path}\n[channels]\na = 720p\n", encoding="utf-8")
        daemon.sync_processes()
        assert daemon.running_threads["https://twitch.tv/a"][0] is thread  # laufende Aufnahme bleibt

        # der Kanal-Thread wurde mit "best" gestartet und beginnt jetzt eine neue Aufnahme
        stop_event = threading.Event()
        used = []

        def start(url, quality, *args):
            used.append(quality)
            stop_event.set()
            raise OSError("reicht für den Test")

        monkeypatch.setattr(recorder, "check_stream_online", lambda url, cfg: True)
        monkeypatch.setattr(recorder, "_start_streamlink", start)
        recorder.record_loop("https://twitch.tv/a", "best", stop_event)
        assert used == ["720p"]
