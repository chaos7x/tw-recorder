"""Test für entrypoint.sh (Docker): Argumente erreichen tw-recorder."""

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "entrypoint.sh"


@pytest.mark.parametrize(("args", "expected"), [
    ([], "tw-recorder -D"),
    (["-v"], "tw-recorder -v"),
    (["-V"], "tw-recorder -V"),
    (["--version"], "tw-recorder --version"),
    (["echo", "hallo"], "hallo"),
])
def test_arguments(tmp_path, args, expected):
    """"docker run IMAGE -v": "command -v -v" meldet Erfolg, gestartet werden sollte dann ein Programm "-v"."""
    fake = tmp_path / "tw-recorder"
    fake.write_text('#!/bin/sh\necho "tw-recorder $*"\n')
    fake.chmod(0o755)
    script = tmp_path / "entrypoint.sh"
    script.write_text(SCRIPT.read_text(encoding="utf-8")
                      .replace("/usr/local/bin/tw-recorder", str(fake))
                      .replace("/app/tw-recorder", str(tmp_path / "fehlt")), encoding="utf-8")

    result = subprocess.run(["sh", str(script), *args], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == expected
