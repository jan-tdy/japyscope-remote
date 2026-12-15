import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "install" / "sync-system-files.sh"


def _unit_block():
    script = SCRIPT.read_text()
    start = script.index("timer_changed=0")
    end = script.index("\nfi\n", script.index("systemctl daemon-reload")) + len("\nfi\n")
    return script[start:end]


def _run(tmp_path, installed_timer):
    source = tmp_path / "release"
    (source / "install" / "systemd").mkdir(parents=True)
    (source / "install" / "systemd" / "japyscope-update.timer").write_text("new timer\n")
    etc = tmp_path / "etc-systemd"
    etc.mkdir()
    if installed_timer is not None:
        (etc / "japyscope-update.timer").write_text(installed_timer)
    log = tmp_path / "systemctl.log"
    block = _unit_block().replace("/etc/systemd/system", str(etc)).replace("/run/systemd/system", str(tmp_path))
    script = (
        "set -euo pipefail\n"
        f'source_dir={source}\n'
        f'systemctl() {{ echo "$*" >> {log}; }}\n'
        'install() { shift 6; cp "$@"; }\n'
        f"{block}\n"
    )
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return log.read_text().splitlines()


def test_a_changed_timer_is_reloaded_and_restarted(tmp_path):
    # A running timer keeps its old schedule until restarted.
    assert _run(tmp_path, "old timer\n") == ["daemon-reload", "try-restart japyscope-update.timer"]


def test_a_new_timer_is_restarted_only_if_it_was_already_running(tmp_path):
    assert _run(tmp_path, None) == ["daemon-reload", "try-restart japyscope-update.timer"]


def test_an_unchanged_timer_is_not_restarted(tmp_path):
    # Restarting would push the next check back by a full interval on every update.
    assert _run(tmp_path, "new timer\n") == ["daemon-reload"]


def test_the_update_timer_does_not_claim_persistence_it_cannot_provide():
    # Persistent= only affects OnCalendar= timers; this one is monotonic.
    assert "Persistent" not in (ROOT / "install" / "systemd" / "japyscope-update.timer").read_text()
