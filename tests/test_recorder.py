"""
Tests für die Hilfsfunktionen von recorder.py (_parse_recorded_filename(),
_write_xattrs(), _ensure_channel_dir(), _remux_recording(),
_monitor_recording() u.a.).

Der alte naive "_"-Split zwischen Kategorie und Titel (cat_title_parts =
rest_after_channel.split("_", 1)) hat mehrteilige Kategorienamen falsch
zugeordnet, sobald die Kategorie selbst einen "_" enthielt (z.B. durch
Leerzeichen-Ersetzung) - der erste Wortteil landete als "Kategorie", der Rest
fälschlich im Titel. Die Kategorie wird jetzt in eckigen Klammern kodiert
(siehe out_pattern in record_loop()), was die Trennung eindeutig macht.
"""

import os
import shutil
import stat
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest


def fake_ffmpeg(calls=None, returncode=0):
    """
    Ersatz für subprocess.run(ffmpeg ...): kopiert Ein- nach Ausgabe und verhält
    sich bei vorhandener Zieldatei wie ffmpeg >= 6 (nichts schreiben, Exit-Code 0).
    """
    def run(cmd, check):
        if calls is not None:
            calls.append(cmd)
        if "-y" in cmd or not os.path.exists(cmd[-1]):
            Path(cmd[-1]).write_bytes(Path(cmd[cmd.index("-i") + 1]).read_bytes())
        return subprocess.CompletedProcess(cmd, returncode)
    return run


class TestParseStartTime:
    def test_seconds_format(self, recorder):
        assert recorder._parse_start_time("2026-09-23", "20-15-42") == datetime(2026, 9, 23, 20, 15, 42, tzinfo=UTC)

    def test_old_minute_format(self, recorder):
        assert recorder._parse_start_time("2026-09-23", "20-15") == datetime(2026, 9, 23, 20, 15, tzinfo=UTC)

    def test_invalid_returns_none(self, recorder):
        assert recorder._parse_start_time("0000-00-00", "00-00") is None


class TestParseRecordedFilename:
    def test_seconds_in_time_are_kept(self, recorder):
        date_str, time_str, *_ = recorder._parse_recorded_filename(
            "2026-09-17_14-30-05_somechannel_[Gaming]_Title", "somechannel"
        )
        assert (date_str, time_str) == ("2026-09-17", "14-30-05")

    def test_multi_word_category_with_underscore_is_not_split(self, recorder):
        full_stem = "2026-09-17_14-30_somechannel_[Just_Chatting]_Some_Cool_Title"

        date_str, time_str, channel, category, title = recorder._parse_recorded_filename(
            full_stem, "somechannel"
        )

        assert date_str == "2026-09-17"
        assert time_str == "14-30"
        assert channel == "somechannel"
        assert category == "Just_Chatting"
        assert title == "Some_Cool_Title"

    def test_category_without_underscore(self, recorder):
        full_stem = "2026-09-17_14-30_somechannel_[Minecraft]_Building_a_house"

        _, _, _, category, title = recorder._parse_recorded_filename(full_stem, "somechannel")

        assert category == "Minecraft"
        assert title == "Building_a_house"

    def test_channel_name_itself_containing_underscore(self, recorder):
        full_stem = "2026-09-17_14-30_some_channel_[Just_Chatting]_Title_here"

        _, _, channel, category, title = recorder._parse_recorded_filename(
            full_stem, "some_channel"
        )

        assert channel == "some_channel"
        assert category == "Just_Chatting"
        assert title == "Title_here"

    def test_missing_category_brackets_falls_back_to_naive_split(self, recorder):
        """Legacy-Format (vor diesem Fix) ohne eckige Klammern - best effort wie zuvor."""
        full_stem = "2026-09-17_14-30_somechannel_Minecraft_Building_a_house"

        _, _, _, category, title = recorder._parse_recorded_filename(full_stem, "somechannel")

        assert category == "Minecraft"
        assert title == "Building_a_house"

    def test_empty_category_and_title_fall_back_to_defaults(self, recorder):
        full_stem = "2026-09-17_14-30_somechannel_[]_"

        _, _, _, category, title = recorder._parse_recorded_filename(full_stem, "somechannel")

        assert category == "NoCategory"
        assert title == "Untitled"

    def test_unexpected_format_missing_channel_prefix(self, recorder):
        """Streamlink hat den Namen unerwartet geschrieben - best effort, kein Crash."""
        full_stem = "2026-09-17_14-30_totally-different-format"

        date_str, time_str, channel, category, title = recorder._parse_recorded_filename(
            full_stem, "somechannel"
        )

        assert date_str == "2026-09-17"
        assert time_str == "14-30"
        assert channel == "somechannel"
        assert category  # kein Crash, irgendein Fallback-Wert
        assert title

    def test_empty_author_from_streamlink_falls_back_cleanly(self, recorder):
        """
        Regression: real auf einem Host beobachtet. Streamlinks {author}-
        Platzhalter im Dateinamen kann leer bleiben, wenn die Twitch-
        Metadaten beim Aufnahmestart noch nicht verfügbar waren (Stream
        gerade erst live) - der Dateiname beginnt dann gar nicht mit dem
        Kanalnamen. Vorher landete "[]_" als Datenmüll im Titel, statt
        sauber auf "Untitled" zurückzufallen.
        """
        full_stem = "2026-09-23_20-00__[]_"

        date_str, time_str, channel, category, title = recorder._parse_recorded_filename(
            full_stem, "somechannel"
        )

        assert date_str == "2026-09-23"
        assert time_str == "20-00"
        assert channel == "somechannel"
        assert category == "NoCategory"
        assert title == "Untitled"


class TestWriteXattrs:
    """
    Dieselben Extended Attributes (dublincore/xdg-Namensschema), die auch
    yt-dlp per --xattrs schreibt - zusätzlich zu den ffmpeg-Container-Tags,
    nicht als deren Ersatz (siehe _write_xattrs()-Docstring).
    """

    def test_sets_all_attributes_on_supported_filesystem(self, recorder, tmp_path):
        target = tmp_path / "recording.mkv"
        target.write_bytes(b"dummy")
        attrs = {
            "user.dublincore.title": "somechannel - Just Chatting: Cool Title (2026-09-17)",
            "user.dublincore.contributor": "somechannel",
            "user.dublincore.date": "2026-09-17",
            "user.dublincore.description": "Cool Title",
            "user.xdg.referrer.url": "https://twitch.tv/somechannel",
        }

        try:
            recorder._write_xattrs(target, attrs)
        except OSError as e:
            pytest.skip(f"Dateisystem unterstützt keine Extended Attributes: {e}")

        for name, value in attrs.items():
            assert os.getxattr(target, name) == value.encode("utf-8")

    def test_unsupported_filesystem_logs_warning_without_raising(self, recorder, tmp_path, monkeypatch, caplog):
        target = tmp_path / "recording.mkv"
        target.write_bytes(b"dummy")

        def raise_not_supported(*args, **kwargs):
            raise OSError("Operation not supported")

        monkeypatch.setattr(recorder.os, "setxattr", raise_not_supported)

        with caplog.at_level("WARNING"):
            recorder._write_xattrs(target, {"user.dublincore.title": "Cool Title"})

        assert "konnte nicht" in caplog.text

    def test_stops_after_first_failure_instead_of_retrying_each_attribute(self, recorder, tmp_path, monkeypatch):
        target = tmp_path / "recording.mkv"
        target.write_bytes(b"dummy")
        call_count = 0

        def raise_always(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            raise OSError("Operation not supported")

        monkeypatch.setattr(recorder.os, "setxattr", raise_always)

        recorder._write_xattrs(target, {"a": "1", "b": "2", "c": "3"})

        assert call_count == 1

    def test_skips_silently_on_platforms_without_setxattr(self, recorder, tmp_path, monkeypatch):
        # FreeBSD/OpenBSD/macOS: os.setxattr existiert gar nicht.
        target = tmp_path / "recording.mkv"
        target.write_bytes(b"dummy")
        monkeypatch.delattr(recorder.os, "setxattr", raising=False)

        recorder._write_xattrs(target, {"user.dublincore.title": "Cool Title"})


class TestBuildOutPattern:
    """
    Regression: out_pattern nutzte bislang Streamlinks eigenen {author}-
    Platzhalter für den Kanalnamen im Dateinamen, obwohl der Kanal bereits
    aus der URL bekannt ist (record_loop()). {author} muss Streamlink erst
    live aus den Twitch-Metadaten auflösen - direkt nach Stream-Start können
    die noch nicht verfügbar sein, wodurch {author} leer blieb (real
    beobachtet: "2026-09-23_20-00__[]_.ts"). Der Kanalname wird jetzt direkt
    eingesetzt statt über einen unzuverlässigen Streamlink-Platzhalter.
    """

    def test_channel_name_is_inserted_directly_not_via_author_placeholder(self, recorder, tmp_path):
        out_pattern = recorder._build_out_pattern(tmp_path, "somechannel")

        assert "{author}" not in out_pattern
        assert "_somechannel_" in out_pattern

    def test_category_and_title_placeholders_remain_streamlink_templates(self, recorder, tmp_path):
        """Kategorie/Titel sind lokal nicht bekannt - bleiben bewusst Streamlink-Platzhalter."""
        out_pattern = recorder._build_out_pattern(tmp_path, "somechannel")

        assert "[{category}]" in out_pattern
        assert "{title}" in out_pattern
        assert "{time:%Y-%m-%d_%H-%M-%S}" in out_pattern

    def test_channel_name_containing_underscore_is_preserved(self, recorder, tmp_path):
        out_pattern = recorder._build_out_pattern(tmp_path, "some_channel")

        assert "_some_channel_" in out_pattern


class TestEnsureChannelDir:
    """
    Regression: out_dir.mkdir(parents=True, exist_ok=True) ohne explizites
    mode= verliert das Gruppen-Schreibrecht durchs Prozess-Umask (Standard-
    Mode 0o777 wird umask-maskiert, z.B. auf 0o755 bei umask 022) - das
    Setgid-Bit selbst wird zwar vom Elternverzeichnis geerbt, das fuer die
    media-pipeline-Gruppe eigentlich noetige g+w aber nicht. Real auf einem
    Host reproduziert: alle von tw-recorder angelegten Kanal-Unterordner
    unter /srv/media-pipeline/recordings/ standen auf 2755 statt 2775,
    wodurch fetchbridge (Gruppenmitglied, aber nicht Owner) dort keine
    Dateien mehr verschieben/loeschen konnte.
    """

    def test_newly_created_dir_gets_2775_regardless_of_umask(self, recorder, tmp_path):
        old_umask = os.umask(0o022)
        try:
            out_dir = tmp_path / "somechannel"
            recorder._ensure_channel_dir(out_dir)
            assert stat.S_IMODE(out_dir.stat().st_mode) == 0o2775
        finally:
            os.umask(old_umask)

    def test_2775_without_setgid_chmod_under_restrict_suid_sgid(self, recorder, tmp_path, monkeypatch):
        """
        Regression: systemd RestrictSUIDSGID=true lehnt chmod() mit Setgid-Bit
        per seccomp ab (EPERM) - der Ordner muss trotzdem 2775 bekommen
        (Setgid geerbt vom Elternverzeichnis, g+w über das mkdir() selbst).
        """
        parent = tmp_path / "recordings"
        parent.mkdir()
        parent.chmod(0o2775)
        real_chmod = Path.chmod

        def restricted_chmod(self, mode, **kwargs):
            if mode & (stat.S_ISUID | stat.S_ISGID):
                raise PermissionError("Operation not permitted")
            return real_chmod(self, mode, **kwargs)

        monkeypatch.setattr(Path, "chmod", restricted_chmod)
        old_umask = os.umask(0o022)
        try:
            out_dir = parent / "somechannel"
            recorder._ensure_channel_dir(out_dir)
            assert stat.S_IMODE(out_dir.stat().st_mode) == 0o2775
            assert os.umask(0o022) == 0o022  # Prozess-Umask wiederhergestellt
        finally:
            os.umask(old_umask)

    def test_existing_dir_permissions_are_not_overwritten(self, recorder, tmp_path):
        """Eine bewusste Admin-Anpassung (z.B. chmod 777) darf nicht bei jedem Recording-Start zurueckgesetzt werden."""
        out_dir = tmp_path / "somechannel"
        out_dir.mkdir()
        out_dir.chmod(0o777)

        recorder._ensure_channel_dir(out_dir)

        assert stat.S_IMODE(out_dir.stat().st_mode) == 0o777

    def test_chmod_failure_logs_warning_without_raising(self, recorder, tmp_path, monkeypatch, caplog):
        out_dir = tmp_path / "somechannel"

        def raise_oserror(self, mode):
            raise OSError("Operation not permitted")

        monkeypatch.setattr(Path, "chmod", raise_oserror)

        with caplog.at_level("WARNING"):
            recorder._ensure_channel_dir(out_dir)  # darf nicht raisen

        assert out_dir.is_dir()
        assert "2775" in caplog.text


class TestMakeGroupWritable:
    def test_sets_0664_regardless_of_umask(self, recorder, tmp_path):
        """ffmpeg legt die .mkv mit Umask 022 als 0644 an - die media-pipeline-Gruppe braucht g+w."""
        old_umask = os.umask(0o022)
        try:
            f = tmp_path / "rec.mkv"
            f.write_bytes(b"data")
            assert stat.S_IMODE(f.stat().st_mode) == 0o644
            recorder._make_group_writable(f)
        finally:
            os.umask(old_umask)
        assert stat.S_IMODE(f.stat().st_mode) == 0o664

    def test_missing_file_only_logs(self, recorder, tmp_path):
        recorder._make_group_writable(tmp_path / "missing.mkv")


class TestSanitizePathComponent:
    def test_replaces_path_special_chars_and_collapses_whitespace(self, recorder):
        assert recorder._sanitize_path_component('Just  Chatting/IRL: "x"', "Fallback") == "Just_Chatting_IRL_x"

    def test_empty_result_uses_fallback(self, recorder):
        assert recorder._sanitize_path_component("  / ", "NoCategory") == "NoCategory"


class TestBuildMetaTitle:
    def test_short_title_is_kept(self, recorder):
        assert (
            recorder._build_meta_title("chan", "Gaming", "Hello World!", "2026-09-23")
            == "chan - Gaming: Hello World! (2026-09-23)"
        )

    def test_long_title_is_truncated_to_95_chars(self, recorder):
        meta_title = recorder._build_meta_title("chan", "Gaming", "x" * 200, "2026-09-23")
        assert len(meta_title) <= 95
        assert meta_title.startswith("chan - Gaming: ")
        assert meta_title.endswith("... (2026-09-23)")

    def test_long_category_does_not_exceed_95_chars(self, recorder):
        meta_title = recorder._build_meta_title("c" * 25, "K" * 70, "Titel", "2026-09-23")
        assert len(meta_title) <= 95
        assert meta_title.endswith("... (2026-09-23)")


class TestRemuxRecording:

    def _cfg(self):
        return {"filename_pattern": "{time:%Y-%m-%d}_{channel}_{category}_{title}.mkv", "use_ionice": False}

    def test_remuxes_latest_ts_and_deletes_it(self, recorder, tmp_path, monkeypatch):
        ts_file = tmp_path / "2026-09-23_20-00_chan_[Just Chatting]_Hello <3.ts"
        ts_file.write_bytes(b"data")
        calls = []

        monkeypatch.setattr(recorder.subprocess, "run", fake_ffmpeg(calls))
        monkeypatch.setattr(recorder, "_write_xattrs", lambda path, attrs: None)

        recorder._remux_recording(tmp_path, "chan", self._cfg())

        assert len(calls) == 1
        assert (tmp_path / "2026-09-23_chan_Just_Chatting_Hello_♥.mkv").read_bytes() == b"data"
        assert "TITLE=chan - Just_Chatting: Hello ♥ (2026-09-23)" in calls[0]
        assert not ts_file.exists()

    def test_remuxed_file_is_group_writable(self, recorder, tmp_path, monkeypatch):
        ts_file = tmp_path / "2026-09-23_20-00_chan_[Gaming]_Title.ts"
        ts_file.write_bytes(b"data")

        class FakeCompleted:
            returncode = 0

        def fake_run(cmd, check):
            # wie ffmpeg: Ausgabe mit Umask-maskiertem Standard-Mode anlegen
            old_umask = os.umask(0o022)
            try:
                open(cmd[-1], "wb").close()
            finally:
                os.umask(old_umask)
            return FakeCompleted()

        monkeypatch.setattr(recorder.subprocess, "run", fake_run)
        monkeypatch.setattr(recorder, "_write_xattrs", lambda path, attrs: None)

        recorder._remux_recording(tmp_path, "chan", self._cfg())

        mkv = tmp_path / "2026-09-23_chan_Gaming_Title.mkv"
        assert stat.S_IMODE(mkv.stat().st_mode) == 0o664

    def test_creation_time_is_local_start_time_in_utc(self, recorder, tmp_path, monkeypatch):
        """Streamlinks {time} ist lokale Zeit - creation_time muss die echte UTC-Startzeit sein."""
        monkeypatch.setenv("TZ", "Europe/Berlin")
        time.tzset()
        try:
            ts_file = tmp_path / "2026-09-23_20-00_chan_[Gaming]_Title.ts"
            ts_file.write_bytes(b"data")
            calls = []

            monkeypatch.setattr(recorder.subprocess, "run", fake_ffmpeg(calls))
            monkeypatch.setattr(recorder, "_write_xattrs", lambda path, attrs: None)

            recorder._remux_recording(tmp_path, "chan", self._cfg())

            assert "creation_time=2026-09-23T18:00:00Z" in calls[0]
            assert "RECORDING_START=2026-09-23T18:00:00Z" in calls[0]
            # Timecode bleibt lokale Zeit (wie Dateiname), nicht UTC
            tc_idx = calls[0].index("-timecode")
            assert calls[0][tc_idx + 1] == "20:00:00:00"
            assert "DATE=20260923" in calls[0]
        finally:
            monkeypatch.undo()
            time.tzset()

    def test_seconds_precise_start_time(self, recorder, tmp_path, monkeypatch):
        monkeypatch.setenv("TZ", "Europe/Berlin")
        time.tzset()
        try:
            ts_file = tmp_path / "2026-09-23_20-00-37_chan_[Gaming]_Title.ts"
            ts_file.write_bytes(b"data")
            calls = []

            monkeypatch.setattr(recorder.subprocess, "run", fake_ffmpeg(calls))
            monkeypatch.setattr(recorder, "_write_xattrs", lambda path, attrs: None)

            recorder._remux_recording(tmp_path, "chan", self._cfg())

            assert "RECORDING_START=2026-09-23T18:00:37Z" in calls[0]
            assert calls[0][calls[0].index("-timecode") + 1] == "20:00:37:00"
        finally:
            monkeypatch.undo()
            time.tzset()

    @pytest.mark.parametrize(("pattern", "expect_flag"), [("{title}.mov", True), ("{title}.MP4", True), ("{title}.mkv", False)])
    def test_movflags_only_for_mov_targets(self, recorder, tmp_path, monkeypatch, pattern, expect_flag):
        (tmp_path / "2026-09-23_20-00-00_chan_[Gaming]_Title.ts").write_bytes(b"data")
        calls = []

        monkeypatch.setattr(recorder.subprocess, "run", fake_ffmpeg(calls))
        monkeypatch.setattr(recorder, "_write_xattrs", lambda path, attrs: None)

        recorder._remux_recording(tmp_path, "chan", {"filename_pattern": pattern, "use_ionice": False})

        assert ("use_metadata_tags" in calls[0]) is expect_flag

    def test_failed_ffmpeg_keeps_ts_file(self, recorder, tmp_path, monkeypatch):
        ts_file = tmp_path / "2026-09-23_20-00_chan_[Gaming]_Title.ts"
        ts_file.write_bytes(b"data")

        class FakeCompleted:
            returncode = 1

        monkeypatch.setattr(recorder.subprocess, "run", lambda cmd, check: FakeCompleted())

        recorder._remux_recording(tmp_path, "chan", self._cfg())

        assert ts_file.exists()

    def test_stale_ts_file_is_skipped(self, recorder, tmp_path, monkeypatch):
        ts_file = tmp_path / "2026-09-23_20-00_chan_[Gaming]_Title.ts"
        ts_file.write_bytes(b"data")
        old = ts_file.stat().st_mtime - 3600
        os.utime(ts_file, (old, old))
        monkeypatch.setattr(recorder.subprocess, "run", lambda *a, **k: pytest.fail("ffmpeg darf nicht laufen"))

        recorder._remux_recording(tmp_path, "chan", self._cfg())

        assert ts_file.exists()

    def test_existing_target_is_not_overwritten_and_ts_not_lost(self, recorder, tmp_path, monkeypatch):
        """
        Zwei Aufnahmen mit gleichem Zielnamen (z.B. Abbruch + Neustart in derselben
        Minute): ffmpeg >= 6 schreibt dann nichts, endet aber mit 0 - die zweite
        .ts wurde gelöscht, ohne dass es eine Kopie gab.
        """
        first = tmp_path / "2026-09-23_chan_Gaming_Title.mkv"
        first.write_bytes(b"first")
        (tmp_path / "2026-09-23_20-00-40_chan_[Gaming]_Title.ts").write_bytes(b"second")

        monkeypatch.setattr(recorder.subprocess, "run", fake_ffmpeg())

        recorder._remux_recording(tmp_path, "chan", self._cfg())

        assert first.read_bytes() == b"first"
        assert (tmp_path / "2026-09-23_chan_Gaming_Title_1.mkv").read_bytes() == b"second"

    @pytest.mark.parametrize("returncode", [1, 255, -15])
    def test_aborted_ffmpeg_leaves_no_partial_target(self, recorder, tmp_path, monkeypatch, caplog, returncode):
        """Dienst-Stop/Platte voll: keine abgeschnittene .mkv für fetchbridge, und eine Meldung im Log."""
        ts_file = tmp_path / "2026-09-23_20-00_chan_[Gaming]_Title.ts"
        ts_file.write_bytes(b"data")
        monkeypatch.setattr(recorder.subprocess, "run", fake_ffmpeg(returncode=returncode))

        with caplog.at_level("WARNING"):
            recorder._remux_recording(tmp_path, "chan", self._cfg())

        assert list(tmp_path.iterdir()) == [ts_file]
        assert "fehlgeschlagen" in caplog.text

    def test_output_is_hidden_until_remux_is_complete(self, recorder, tmp_path, monkeypatch):
        """Wird tw-recorder selbst mitten im Remux gekillt, darf nichts Halbes unter echtem Namen liegen."""
        ts_file = tmp_path / "2026-09-23_20-00_chan_[Gaming]_Title.ts"
        ts_file.write_bytes(b"data")
        seen = []

        def killed(cmd, check):
            Path(cmd[-1]).write_bytes(b"half")
            seen.extend(p.name for p in tmp_path.iterdir() if p != ts_file)
            raise KeyboardInterrupt

        monkeypatch.setattr(recorder.subprocess, "run", killed)
        with pytest.raises(KeyboardInterrupt):
            recorder._remux_recording(tmp_path, "chan", self._cfg())
        assert seen and all(name.startswith(".") for name in seen)

        # der nächste Remux räumt den Rest weg
        monkeypatch.setattr(recorder.subprocess, "run", fake_ffmpeg())
        recorder._remux_recording(tmp_path, "chan", self._cfg())
        assert [p.name for p in tmp_path.iterdir()] == ["2026-09-23_chan_Gaming_Title.mkv"]

    @pytest.mark.parametrize("title", ["Rank 1. Los gehts", "Patch v1.2", "Hallo...", "ohne Punkt"])
    def test_dot_in_title_is_not_taken_for_the_extension(self, recorder, tmp_path, monkeypatch, title):
        """Pattern ohne Endung (so im README): ein Punkt im Titel ergab ein für ffmpeg unbekanntes Format."""
        (tmp_path / f"2026-09-23_20-00-00_chan_[Gaming]_{title}.ts").write_bytes(b"data")
        monkeypatch.setattr(recorder.subprocess, "run", fake_ffmpeg())

        recorder._remux_recording(tmp_path, "chan", {"filename_pattern": "{channel}_{title}", "use_ionice": False})

        assert [p.name for p in tmp_path.iterdir()] == [f"chan_{title.replace(' ', '_')}.mkv"]

    def test_too_long_multibyte_name_is_truncated(self, recorder, tmp_path, monkeypatch):
        """streamlink kürzt die .ts auf 255 Bytes, ein längeres filename_pattern scheiterte dann (ENAMETOOLONG)."""
        prefix = "2026-09-23_20-00-00_chan_[Gaming]_"
        title = "配信" * ((255 - len(prefix) - 3) // 6)
        cfg = {"filename_pattern": "Twitch_{time:%Y-%m-%d_%H-%M-%S}_{channel}_{category}_{title}.mkv", "use_ionice": False}
        monkeypatch.setattr(recorder.subprocess, "run", fake_ffmpeg())

        for data in (b"first", b"second"):
            (tmp_path / f"{prefix}{title}.ts").write_bytes(data)
            recorder._remux_recording(tmp_path, "chan", cfg)

        results = sorted(tmp_path.iterdir())
        assert {p.suffix for p in results} == {".mkv"}
        assert {p.read_bytes() for p in results} == {b"first", b"second"}

    @pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg nicht installiert")
    def test_audio_only_recording_with_real_ffmpeg(self, recorder, tmp_path):
        """Twitch-Qualität audio_only: ohne Videospur brach ffmpeg an "-map 0:v" ab."""
        ts_file = tmp_path / "2026-09-23_20-00-00_chan_[Gaming]_Title.ts"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine", "-t", "1",
                        "-c:a", "aac", str(ts_file)], check=True)

        recorder._remux_recording(tmp_path, "chan", self._cfg())

        assert [p.name for p in tmp_path.iterdir()] == ["2026-09-23_chan_Gaming_Title.mkv"]

    @pytest.mark.parametrize("pattern", ["{}.mkv", "{0}_{title}.mkv", "{title.foo}.mkv", "{unbekannt}.mkv", "{title"])
    def test_broken_pattern_uses_fallback_name(self, recorder, tmp_path, monkeypatch, pattern):
        (tmp_path / "2026-09-23_20-00-00_chan_[Gaming]_Title.ts").write_bytes(b"data")
        monkeypatch.setattr(recorder.subprocess, "run", fake_ffmpeg())

        recorder._remux_recording(tmp_path, "chan", {"filename_pattern": pattern, "use_ionice": False})

        assert [p.name for p in tmp_path.iterdir()] == ["2026-09-23_20-00-00_chan_Gaming_Title.mkv"]


class TestMonitorRecording:

    class FakeProc:
        def __init__(self):
            self.terminated = False

        def poll(self):
            return 0 if self.terminated else None

        def terminate(self):
            self.terminated = True

        def wait(self, timeout):
            return 0

        def kill(self):
            pass

    def test_stop_event_terminates_process(self, recorder, monkeypatch):
        import threading

        stop_event = threading.Event()
        stop_event.set()
        proc = self.FakeProc()
        cfg = {"sleep_interval": 60, "split_on_title_change": False, "title_check_interval": 60}

        outcome, _ = recorder._monitor_recording(proc, "https://twitch.tv/chan", "chan", cfg, stop_event)

        assert outcome == recorder.ENDED
        assert proc.terminated

    def test_title_change_triggers_split(self, recorder, monkeypatch):
        import threading

        infos = iter([
            {"online": True, "title": "A", "category": "Gaming"},
            {"online": True, "title": "B", "category": "Gaming"},
        ])
        monkeypatch.setattr(recorder, "get_stream_info", lambda url, cfg: next(infos))
        monkeypatch.setattr(recorder.time, "sleep", lambda s: None)
        proc = self.FakeProc()
        cfg = {"sleep_interval": 60, "split_on_title_change": True, "title_check_interval": 0}

        outcome, _ = recorder._monitor_recording(proc, "https://twitch.tv/chan", "chan", cfg, threading.Event())

        assert outcome == recorder.SPLIT
        assert proc.terminated

    def test_split_works_if_first_title_query_failed(self, recorder, monkeypatch):
        """War die API beim Aufnahmestart kurz gestört, blieb der Split für den ganzen Stream aus."""
        import threading

        infos = iter([
            None,
            {"online": True, "title": "A", "category": "Gaming"},
            {"online": True, "title": "B", "category": "Gaming"},
        ])
        proc = self.FakeProc()

        def info(url, cfg):
            result = next(infos, "ende")
            if result == "ende":
                proc.terminated = True
                return None
            return result

        monkeypatch.setattr(recorder, "get_stream_info", info)
        polls = iter([None] * 5)
        monkeypatch.setattr(proc, "poll", lambda: next(polls, 0))
        monkeypatch.setattr(recorder.time, "sleep", lambda s: None)
        cfg = {"sleep_interval": 60, "split_on_title_change": True, "title_check_interval": 0}

        outcome, _ = recorder._monitor_recording(proc, "https://twitch.tv/chan", "chan", cfg, threading.Event())

        assert outcome == recorder.SPLIT

    def test_skip_marker_terminates_process(self
, recorder, skip, config, tmp_path, monkeypatch):
        import threading

        monkeypatch.setattr(config, "SKIP_DIR", tmp_path)
        skip.write_marker("chan")
        monkeypatch.setattr(recorder.time, "sleep", lambda s: None)
        proc = self.FakeProc()
        cfg = {"sleep_interval": 60, "split_on_title_change": False, "title_check_interval": 60}

        outcome, _ = recorder._monitor_recording(proc, "https://twitch.tv/Chan", "Chan", cfg, threading.Event())

        assert outcome == recorder.SKIPPED
        assert proc.terminated


class TestDiscardRecording:
    def test_deletes_fresh_ts(self, recorder, tmp_path):
        ts_file = tmp_path / "2026-11-20_18-00-00_chan_[Cat]_Titel.ts"
        ts_file.write_bytes(b"x")

        recorder._discard_recording(tmp_path, "chan")

        assert not ts_file.exists()

    def test_keeps_stale_ts_from_earlier_run(self, recorder, tmp_path):
        ts_file = tmp_path / "old.ts"
        ts_file.write_bytes(b"x")
        old = ts_file.stat().st_mtime - 3600
        os.utime(ts_file, (old, old))

        recorder._discard_recording(tmp_path, "chan")

        assert ts_file.exists()


class TestSkipActive:
    def test_no_marker_does_not_query_api(self, recorder, config, tmp_path, monkeypatch):
        monkeypatch.setattr(config, "SKIP_DIR", tmp_path)
        monkeypatch.setattr(recorder, "get_stream_info", lambda *a: pytest.fail("kein API-Aufruf ohne Marker"))

        assert recorder._skip_active("chan", "https://twitch.tv/chan", {}) is False

    def test_marker_binds_and_skips_same_stream(self, recorder, skip, config, tmp_path, monkeypatch):
        monkeypatch.setattr(config, "SKIP_DIR", tmp_path)
        skip.write_marker("chan")
        monkeypatch.setattr(recorder, "get_stream_info",
                            lambda *a: {"online": True, "title": "", "category": "", "id": "1"})

        assert recorder._skip_active("chan", "https://twitch.tv/chan", {}) is True
        assert skip.read_marker("chan")["stream_id"] == "1"


class TestRecordLoop:
    """record_loop() mit ersetztem Streamlink, Remux und Twitch-Abruf."""

    URL = "https://twitch.tv/chan"

    @pytest.fixture
    def loop(self, recorder, config, tmp_path, monkeypatch):
        """Startumgebung; jeder Test ersetzt nur, was ihn interessiert."""
        import threading

        cfg = {"sleep_interval": 0, "storage_dir": tmp_path, "split_on_title_change": False,
               "title_check_interval": 0, "user_token": "", "webbrowser": True,
               "filename_pattern": "{title}.mkv", "use_ionice": False}
        monkeypatch.setattr(config, "load_config", lambda: dict(cfg))
        monkeypatch.setattr(config, "SKIP_DIR", tmp_path / "skip")
        monkeypatch.setattr(recorder.time, "sleep", lambda s: None)
        monkeypatch.setattr(recorder, "check_stream_online", lambda url, cfg: True)
        monkeypatch.setattr(recorder, "get_stream_info", lambda url, cfg: None)
        stop_event = threading.Event()
        # Sicherheitsnetz: kein Test darf in der Endlosschleife hängen bleiben
        timer = threading.Timer(5, stop_event.set)
        timer.start()
        yield stop_event
        timer.cancel()

    def test_skip_does_not_delete_earlier_recording(self, recorder, skip, config, tmp_path, monkeypatch, loop):
        """
        Skip, bevor streamlink eine Datei angelegt hat: gelöscht wurde dann die
        noch vorhandene .ts der vorigen Aufnahme (Remux kurz zuvor fehlgeschlagen).
        """
        config.SKIP_DIR.mkdir()
        skip.write_marker("chan")
        earlier = tmp_path / "chan" / "2026-09-23_20-00-00_chan_[Gaming]_Title.ts"
        earlier.parent.mkdir()
        earlier.write_bytes(b"data")
        monkeypatch.setattr(recorder, "_skip_active", lambda *a: False)
        monkeypatch.setattr(recorder, "_start_streamlink", lambda *a: None)

        def monitor(proc, url, channel, cfg, stop_event):
            stop_event.set()
            return recorder.SKIPPED, cfg

        monkeypatch.setattr(recorder, "_monitor_recording", monitor)

        recorder.record_loop(self.URL, "best", loop)

        assert earlier.exists()

    def test_own_recording_is_remuxed_even_if_last_write_is_old(self, recorder, tmp_path, monkeypatch, loop):
        """Über 300s ohne Daten am Ende (Werbepause): die gerade beendete Aufnahme blieb sonst als .ts liegen."""
        monkeypatch.setattr(recorder.subprocess, "run", fake_ffmpeg())

        def start(*args):
            ts_file = tmp_path / "chan" / "2026-09-23_20-00-00_chan_[Gaming]_Title.ts"
            ts_file.write_bytes(b"data")
            old = time.time() - 400
            os.utime(ts_file, (old, old))

        def monitor(proc, url, channel, cfg, stop_event):
            stop_event.set()
            return recorder.ENDED, cfg

        monkeypatch.setattr(recorder, "_start_streamlink", start)
        monkeypatch.setattr(recorder, "_monitor_recording", monitor)

        recorder.record_loop(self.URL, "best", loop)

        assert [p.name for p in (tmp_path / "chan").iterdir()] == ["Title.mkv"]

    def test_error_while_monitoring_stops_streamlink_and_remuxes(self, recorder, tmp_path, monkeypatch, loop):
        """Ein Fehler in der Überwachung ließ streamlink unbeaufsichtigt weiterlaufen, der Teil wurde nie remuxed."""
        proc = subprocess.Popen(["sleep", "60"])
        monkeypatch.setattr(recorder.subprocess, "run", fake_ffmpeg())

        def start(*args):
            (tmp_path / "chan" / "2026-09-23_20-00-00_chan_[Gaming]_Title.ts").write_bytes(b"data")
            return proc

        def monitor(*args):
            loop.set()
            raise ValueError("kaputte Config")

        monkeypatch.setattr(recorder, "_start_streamlink", start)
        monkeypatch.setattr(recorder, "_monitor_recording", monitor)
        try:
            recorder.record_loop(self.URL, "best", loop)
            assert proc.poll() is not None
        finally:
            proc.kill()
            proc.wait()
        assert (tmp_path / "chan" / "Title.mkv").exists()

    def test_temporary_error_does_not_end_channel_monitoring(self, recorder, monkeypatch, loop, caplog):
        """z.B. Speicher kurz nicht eingehängt: der Kanal-Thread starb und kam erst nach einer Config-Änderung wieder."""
        calls = []

        def ensure(out_dir):
            calls.append(out_dir)
            if len(calls) < 3:
                raise PermissionError("Read-only file system")
            loop.set()

        monkeypatch.setattr(recorder, "_ensure_channel_dir", ensure)
        monkeypatch.setattr(recorder, "check_stream_online", lambda url, cfg: False)

        with caplog.at_level("WARNING"):
            recorder.record_loop(self.URL, "best", loop)

        assert len(calls) == 3
        assert caplog.text.count("Read-only file system") == 1

    def test_unusable_lock_file_is_reported(self, recorder, tmp_path, monkeypatch, loop, caplog):
        """z.B. root-eigene .record.lock nach manuellem Start: der Kanal wurde ohne jede Meldung nie aufgenommen."""
        (tmp_path / "chan" / ".record.lock").mkdir(parents=True)  # nicht öffenbar, auch nicht für root
        polls = []

        def online(url, cfg):
            polls.append(url)
            if len(polls) == 3:
                loop.set()
            return True

        monkeypatch.setattr(recorder, "check_stream_online", online)

        with caplog.at_level("WARNING"):
            recorder.record_loop(self.URL, "best", loop)

        assert caplog.text.count("Lock-Datei nicht nutzbar") == 1

    def test_stop_interrupts_waiting_between_polls(self, recorder, config, monkeypatch, loop):
        """Jeder Dienst-Stop dauerte die vollen 10s, weil wartende Kanäle das Stop-Signal erst nach sleep_interval sahen."""
        import threading

        cfg = config.load_config() | {"sleep_interval": 3}
        monkeypatch.setattr(config, "load_config", lambda: cfg)
        monkeypatch.setattr(recorder.time, "sleep", threading.Event().wait)  # echtes Warten
        monkeypatch.setattr(recorder, "check_stream_online", lambda url, cfg: False)
        thread = threading.Thread(target=recorder.record_loop, args=(self.URL, "best", loop), daemon=True)
        thread.start()
        thread.join(0.2)
        loop.set()
        thread.join(1)
        assert not thread.is_alive()

    def _leftover(self, tmp_path, name="2026-09-23_20-00-00_chan_[Gaming]_Title.ts", age=400, data=b"data"):
        ts_file = tmp_path / "chan" / name
        ts_file.parent.mkdir(exist_ok=True)
        ts_file.write_bytes(data)
        os.utime(ts_file, (time.time() - age,) * 2)
        return ts_file

    def _fake_ffmpeg_on_path(self, tmp_path, monkeypatch, body):
        """ffmpeg-Ersatz als echtes Programm (Nachholen nutzt Popen statt run)."""
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "ffmpeg").write_text("#!/bin/sh\nfor out; do :; done\n" + body)
        (bin_dir / "ffmpeg").chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    def _run_offline(self, recorder, monkeypatch, loop, polls=2):
        seen = []

        def offline(url, cfg):
            seen.append(url)
            if len(seen) >= polls:
                loop.set()
            return False

        monkeypatch.setattr(recorder, "check_stream_online", offline)
        recorder.record_loop(self.URL, "best", loop)

    def test_leftover_is_recovered_while_offline(self, recorder, tmp_path, monkeypatch, loop):
        """.ts aus einem früheren Lauf (Dienst-Stop während des Remux) wird nachgeholt."""
        self._leftover(tmp_path)
        self._fake_ffmpeg_on_path(tmp_path, monkeypatch, 'echo mkv > "$out"\n')

        self._run_offline(recorder, monkeypatch, loop, polls=3)

        assert [p.name for p in (tmp_path / "chan").iterdir()] == ["Title.mkv"]

    def test_leftover_with_mtime_in_the_future_is_recovered(self, recorder, tmp_path, monkeypatch, loop):
        """Uhr ging bei der Aufnahme vor: die .ts blieb liegen, bis die Uhr das Datum erreicht."""
        self._leftover(tmp_path, age=-86400)
        self._fake_ffmpeg_on_path(tmp_path, monkeypatch, 'echo mkv > "$out"\n')

        self._run_offline(recorder, monkeypatch, loop, polls=3)

        assert [p.name for p in (tmp_path / "chan").iterdir()] == ["Title.mkv"]

    @pytest.mark.parametrize("kwargs", [
        {"age": 10},                    # könnte noch geschrieben werden
        {"age": -10},                   # ebenso, Uhr minimal zurückgestellt
        {"name": "eigenes-video.ts"},   # keine Aufnahme von tw-recorder
        {"data": b""},
    ])
    def test_other_ts_files_are_left_alone(self, recorder, tmp_path, monkeypatch, loop, kwargs):
        ts_file = self._leftover(tmp_path, **kwargs)
        self._fake_ffmpeg_on_path(tmp_path, monkeypatch, 'echo mkv > "$out"\n')

        self._run_offline(recorder, monkeypatch, loop, polls=3)

        assert list((tmp_path / "chan").iterdir()) == [ts_file]

    def test_no_recovery_while_skip_is_set(self, recorder, skip, config, tmp_path, monkeypatch, loop):
        config.SKIP_DIR.mkdir()
        skip.write_marker("chan")
        ts_file = self._leftover(tmp_path)
        self._run_offline(recorder, monkeypatch, loop, polls=3)
        assert ts_file.exists()

    def test_failed_recovery_is_not_repeated_on_every_poll(self, recorder, tmp_path, monkeypatch, loop, caplog):
        ts_file = self._leftover(tmp_path)
        self._fake_ffmpeg_on_path(tmp_path, monkeypatch, "exit 1\n")

        with caplog.at_level("WARNING"):
            self._run_offline(recorder, monkeypatch, loop, polls=4)

        assert ts_file.exists()
        assert caplog.text.count("fehlgeschlagen") == 1

    def test_recovery_is_aborted_when_channel_goes_live(self, recorder, tmp_path, monkeypatch, loop):
        """Ein langer Nachhol-Remux darf den Beginn eines neuen Streams nicht kosten."""
        ts_file = self._leftover(tmp_path)
        started = tmp_path / "started"
        self._fake_ffmpeg_on_path(tmp_path, monkeypatch, f'echo half > "$out"\ntouch {started}\nexec sleep 60\n')
        # Poll, Prüfung vor dem ffmpeg-Start, Prüfung währenddessen, nächster Poll
        online = iter([False, False, True, True])
        monkeypatch.setattr(recorder, "check_stream_online", lambda url, cfg: next(online))
        monkeypatch.setattr(recorder, "_start_streamlink", lambda *a: loop.set())
        monkeypatch.setattr(recorder, "_monitor_recording", lambda *a: (recorder.SKIPPED, a[3]))
        monkeypatch.setattr(recorder, "_discard_recording", lambda *a: None)
        monkeypatch.setattr(recorder.skip, "read_marker", lambda c: {"keep": False, "stream_id": "1"})

        start = time.monotonic()
        recorder.record_loop(self.URL, "best", loop)

        assert started.exists()
        assert time.monotonic() - start < 4
        assert list(ts_file.parent.iterdir()) == [ts_file]  # .ts da, keine halbe Datei


class TestStopProcess:
    def test_killed_process_is_reaped(self, recorder):
        proc = subprocess.Popen(["sh", "-c", "trap '' TERM; echo ok; while :; do sleep 0.1; done"],
                                stdout=subprocess.PIPE)
        with proc:
            proc.stdout.readline()
            recorder._stop_process(proc, timeout=0.2)
            assert proc.returncode is not None


class TestStartStreamlink:
    def test_undecodable_output_does_not_block_streamlink(self, recorder, tmp_path, monkeypatch):
        """Ungültiges UTF-8 beendete den Lese-Thread, danach blockierte streamlink an der vollen Pipe."""
        fake = tmp_path / "streamlink"
        fake.write_text("#!/bin/sh\nprintf 'Titel \\377\\n'\nhead -c 300000 /dev/zero | tr '\\0' x\n")
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

        proc = recorder._start_streamlink("url", "best", "chan", "out", {"streamlink_loglevel": "info"}, [])
        try:
            assert proc.wait(timeout=5) == 0
        finally:
            proc.kill()
            proc.wait()

    def test_output_pipe_is_closed_at_process_end(self, recorder):
        """Pro Aufnahme blieb eine Pipe offen, bis der Garbage Collector sie einsammelte."""
        proc = subprocess.Popen(["echo", "x"], stdout=subprocess.PIPE, text=True)
        recorder._pump_subprocess_output(proc, "chan")
        assert proc.stdout.closed
        proc.wait()
