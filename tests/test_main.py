"""Tests für main.py: Kommandozeilen-Argumente."""

import sys

import pytest


@pytest.mark.parametrize("option", ["--skip", "--unskip"])
def test_empty_channel_is_an_error(monkeypatch, capsys, option):
    """--skip "$KANAL" mit leerer Variable zeigte nur die Hilfe und endete mit Exit-Code 0."""
    from tw_recorder import main

    monkeypatch.setattr(sys, "argv", ["tw-recorder", option, ""])
    with pytest.raises(SystemExit) as exc:
        main.main()

    assert exc.value.code == 2
    assert "Ungültiger Kanalname" in capsys.readouterr().out
