"""
Test für debian/init.d/tw-recorder (Devuan/sysvinit) mit echtem
start-stop-daemon. Braucht root (--chuid) und Debians lsb-Funktionen, läuft
daher z.B. nicht auf den GitHub-Runnern.
"""

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "debian" / "init.d" / "tw-recorder"

pytestmark = pytest.mark.skipif(
    os.geteuid() != 0 or shutil.which("start-stop-daemon") is None
    or not os.path.exists("/lib/lsb/init-functions"),
    reason="braucht root, start-stop-daemon und lsb-base",
)


@pytest.fixture
def initd(tmp_path):
    """Kopie des Skripts mit Testpfaden; der Dienst ist wie das Original ein Python-Skript."""
    pids = tmp_path / "pids"
    daemon = tmp_path / "tw-recorder"
    daemon.write_text(
        f"#!{sys.executable}\nimport os, time\n"
        f"open({str(pids)!r}, 'a').write(f'{{os.getpid()}}\\n')\ntime.sleep(60)\n"
    )
    daemon.chmod(0o755)
    text = SCRIPT.read_text(encoding="utf-8")
    text = text.replace("DAEMON=/usr/bin/tw-recorder", f"DAEMON={daemon}")
    text = text.replace("RUN_AS=tw-recorder", "RUN_AS=root").replace("/run/$NAME", f"{tmp_path}/run-$NAME")
    script = tmp_path / "initd"
    script.write_text(text)

    def run(action):
        # DEVNULL statt Pipe: der Hintergrunddienst würde eine Pipe offen halten
        code = subprocess.run(["sh", str(script), action], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, check=False, timeout=30).returncode
        time.sleep(0.5)
        return code

    def running():
        if not pids.exists():
            return []
        return [p for p in pids.read_text().split() if os.path.exists(f"/proc/{p}")]

    yield run, running
    for pid in running():
        os.kill(int(pid), 9)


def test_second_start_does_not_launch_second_daemon(initd):
    """--exec vergleicht mit dem Python-Interpreter und passte nie: "start" startete eine zweite Instanz."""
    run, running = initd
    assert run("start") == 0
    assert len(running()) == 1
    assert run("start") == 0
    assert len(running()) == 1
    assert run("stop") == 0
    assert running() == []


def test_restart_and_stop_of_stopped_service(initd):
    """"restart" bei gestopptem Dienst brach nach dem Stoppen ab und startete nichts."""
    run, running = initd
    assert run("stop") == 0
    assert run("restart") == 0
    assert len(running()) == 1
