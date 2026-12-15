import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "install" / "sync-system-files.sh"


def _unit_block():
    script = SCRIPT.read_text()
    start = script.index("timer_changed=0")
    end = script.index("\nfi\n", script.index("systemctl daemon-reload")) + len("\nfi\n")
    return script[start:end]


def _run(tmp_path, installed, fail_enable=False):
    """Run the unit-sync block against a release shipping a timer, a new service and a oneshot without [Install]."""
    source = tmp_path / "release"
    systemd = source / "install" / "systemd"
    systemd.mkdir(parents=True)
    (systemd / "japyscope-update.timer").write_text("[Timer]\nnew\n[Install]\nWantedBy=timers.target\n")
    (systemd / "japyscope-new.service").write_text("[Service]\nExecStart=/bin/true\n[Install]\nWantedBy=multi-user.target\n")
    (systemd / "japyscope-oneshot.service").write_text("[Service]\nType=oneshot\n")
    etc = tmp_path / "etc-systemd"
    etc.mkdir()
    for name, text in installed.items():
        (etc / name).write_text(text)
    log = tmp_path / "systemctl.log"
    block = _unit_block().replace("/etc/systemd/system", str(etc)).replace("/run/systemd/system", str(tmp_path))
    enable = "return 1" if fail_enable else ":"
    script = (
        "set -euo pipefail\n"
        f"source_dir={source}\n"
        f'systemctl() {{ echo "$*" >> {log}; [[ "$1" == enable ]] && {{ {enable}; }} || :; }}\n'
        'install() { shift 6; cp "$@"; }\n'
        f"{block}\n"
    )
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return log.read_text().splitlines(), result.stderr


def test_a_changed_timer_is_reloaded_and_restarted(tmp_path):
    # A running timer keeps its old schedule until restarted.
    calls, _ = _run(tmp_path, {"japyscope-update.timer": "old\n", "japyscope-new.service": "x", "japyscope-oneshot.service": "x"})
    assert calls == ["daemon-reload", "try-restart japyscope-update.timer"]


def test_an_unchanged_timer_is_not_restarted(tmp_path):
    # Restarting would push the next check back by a full interval on every update.
    same = "[Timer]\nnew\n[Install]\nWantedBy=timers.target\n"
    calls, _ = _run(tmp_path, {"japyscope-update.timer": same, "japyscope-new.service": "x", "japyscope-oneshot.service": "x"})
    assert calls == ["daemon-reload"]


def test_a_unit_the_device_never_had_is_enabled_and_started(tmp_path):
    # Otherwise a service added by a release sits copied but never runs until someone enables it by hand.
    calls, _ = _run(tmp_path, {"japyscope-update.timer": "old\n", "japyscope-oneshot.service": "x"})
    assert calls == ["daemon-reload", "try-restart japyscope-update.timer", "enable --now japyscope-new.service"]


def test_units_without_an_install_section_and_units_already_present_are_left_alone(tmp_path):
    # An existing unit may have been disabled on purpose (install.sh --no-ap); a oneshot has nothing to enable.
    calls, _ = _run(tmp_path, {"japyscope-update.timer": "old\n", "japyscope-new.service": "disabled on purpose"})
    assert not any(call.startswith("enable") for call in calls)


def test_a_unit_that_cannot_be_enabled_does_not_abort_the_sync(tmp_path):
    calls, stderr = _run(tmp_path, {"japyscope-update.timer": "old\n"}, fail_enable=True)
    assert "enable --now japyscope-new.service" in calls
    assert "could not enable japyscope-new.service" in stderr


def test_the_update_timer_does_not_claim_persistence_it_cannot_provide():
    # Persistent= only affects OnCalendar= timers; this one is monotonic.
    assert "Persistent" not in (ROOT / "install" / "systemd" / "japyscope-update.timer").read_text()
