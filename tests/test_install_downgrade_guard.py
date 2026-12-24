import subprocess
from pathlib import Path


ROOT = Path(__file__).parents[1]


def read(relative_path):
    return (ROOT / relative_path).read_text(encoding="utf-8")


def test_installer_parses_force_flag():
    installer = read("install/install.sh")
    assert "force=0" in installer
    assert "--force) force=1 ;;" in installer


def test_installer_refuses_to_silently_switch_current_to_a_different_version():
    # install.sh and the OTA updater (install/update.py) both flip the same
    # /opt/japyscope/current symlink. Re-running install.sh from a stale
    # checkout (no `git pull` since an OTA update advanced current) must not
    # silently relink current back to the old version it resolves to.
    installer = read("install/install.sh")
    assert "-L /opt/japyscope/current" in installer
    assert 'active_version=$(basename "$(readlink -f /opt/japyscope/current)")' in installer
    assert 'active_version != "$version"' in installer
    assert "Refusing to switch /opt/japyscope/current" in installer
    assert "exit 1" in installer.split("Refusing to switch")[1][:600]


def test_downgrade_guard_is_skipped_for_fresh_installs_and_factory_chroot():
    installer = read("install/install.sh")
    # A fresh install (no current symlink yet) and install-factory.sh's
    # chroot runs (JAPYSCOPE_VERSION_OVERRIDE set, no live current of its
    # own) must not be blocked by the guard.
    assert "$force -eq 0 && -z ${JAPYSCOPE_VERSION_OVERRIDE:-} && -L /opt/japyscope/current" in installer


def test_downgrade_guard_logic_blocks_mismatch_and_force_overrides():
    # Exercise the actual guard logic in isolation (no apt/systemd/root
    # needed) by extracting just the guard block and running it in a bash
    # sandbox with a fake /opt/japyscope/current.
    installer = read("install/install.sh")
    start = installer.index("if [[ $force -eq 0 && -z ${JAPYSCOPE_VERSION_OVERRIDE:-}")
    end = installer.index("\nfi\n", start) + len("\nfi")
    guard = installer[start:end]

    def run_guard(tmp_path, version, force, active_dir_name):
        current = tmp_path / "current"
        release = tmp_path / "releases" / active_dir_name
        release.mkdir(parents=True)
        current.symlink_to(release)
        script = f"""
set -euo pipefail
force={1 if force else 0}
version={version!r}
script_dir={str(ROOT / "install")!r}
{guard.replace("/opt/japyscope/current", str(current))}
echo NOT-BLOCKED
"""
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True)

    def make(tmp_path):
        d = tmp_path
        d.mkdir(exist_ok=True)
        return d

    import tempfile

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        result = run_guard(make(tmp / "mismatch"), version="v0.6.0-12-ge439ae6", force=False, active_dir_name="v0.7.0")
        assert result.returncode == 1, result.stderr
        assert "Refusing to switch" in result.stderr
        assert "NOT-BLOCKED" not in result.stdout

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        result = run_guard(make(tmp / "forced"), version="v0.6.0-12-ge439ae6", force=True, active_dir_name="v0.7.0")
        assert result.returncode == 0, result.stderr
        assert "NOT-BLOCKED" in result.stdout

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        result = run_guard(make(tmp / "same"), version="v0.7.0", force=False, active_dir_name="v0.7.0")
        assert result.returncode == 0, result.stderr
        assert "NOT-BLOCKED" in result.stdout


def test_guard_allows_a_newer_checkout_after_git_pull_and_blocks_only_older_ones(tmp_path):
    # #400: the documented `git pull && sudo install/install.sh` always has a
    # checkout version different from (newer than) the active release.
    installer = read("install/install.sh")
    start = installer.index("if [[ $force -eq 0 && -z ${JAPYSCOPE_VERSION_OVERRIDE:-}")
    end = installer.index("\nfi\n", start) + len("\nfi")
    guard = installer[start:end]

    def run_guard(name, version, active):
        base = tmp_path / name
        release = base / "releases" / active
        release.mkdir(parents=True)
        (base / "current").symlink_to(release)
        script = f"""
set -euo pipefail
force=0
version={version!r}
script_dir={str(ROOT / "install")!r}
{guard.replace("/opt/japyscope/current", str(base / "current"))}
echo NOT-BLOCKED
"""
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True)

    for index, (version, active) in enumerate([
        ("v0.6.0-20-gbbbbbbb", "v0.6.0-12-gaaaaaaa"),
        ("v0.7.0", "v0.6.0"),
        ("V0.48.0", "V0.47.0"),
        ("0123abc", "v0.6.0"),  # unparseable checkout version: treated as an update
    ]):
        result = run_guard(f"newer{index}", version, active)
        assert result.returncode == 0, (version, active, result.stderr)
        assert "NOT-BLOCKED" in result.stdout

    for index, (version, active) in enumerate([("v0.6.0", "v0.7.0"), ("V0.47.0", "v0.48.0")]):
        result = run_guard(f"older{index}", version, active)
        assert result.returncode == 1, (version, active, result.stdout)
        assert "Refusing to switch" in result.stderr


def test_installer_shares_the_update_lock_and_waits_for_an_idle_mount():
    installer = read("install/install.sh")
    assert "/opt/japyscope/.update.lock" in installer and "flock -w" in installer  # #403
    assert ".current.new" not in installer  # update.py's temp name; install.sh uses its own
    assert "update.py" in installer and "wait-idle" in installer  # #407
    assert installer.index("wait-idle") < installer.index("systemctl restart japyscope-app.service")


def test_rerun_keeps_the_live_release_without_a_marker_and_removes_a_stale_one(tmp_path):
    # An OTA-installed release (no .install-complete) that `current` points at
    # is running: install.sh must keep it. A leftover directory that is not
    # current is an interrupted install and is still removed.
    installer = read("install/install.sh")
    start = installer.index('marker="$release_dir/.install-complete"')
    end = installer.index("if [[ -e $release_dir ]]; then", start)
    block = installer[start:end]

    def run(live, stale):
        releases = tmp_path / "releases"
        releases.mkdir(exist_ok=True)
        for name in ("v1.2.3", "v1.2.4"):
            (releases / name).mkdir(exist_ok=True)
            (releases / name / "app.py").write_text("x")
        current = tmp_path / "current"
        current.unlink(missing_ok=True)
        current.symlink_to(releases / live)
        script = f"""
set -euo pipefail
release_dir={releases / stale}
{block.replace("/opt/japyscope/current", str(current))}
"""
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True), releases / stale

    result, release = run(live="v1.2.3", stale="v1.2.3")
    assert result.returncode == 0, result.stderr
    assert (release / "app.py").exists()
    assert (release / ".install-complete").exists()

    result, release = run(live="v1.2.3", stale="v1.2.4")
    assert result.returncode == 0, result.stderr
    assert not release.exists()


def test_installer_apt_lock_probe_sees_a_lock_held_the_way_apt_takes_it(tmp_path):
    # apt/dpkg lock with fcntl(F_SETLK), which flock(1) never conflicts with.
    import sys
    installer = read("install/install.sh")
    start = installer.index("apt_lock_free() {")
    function = installer[start:installer.index("\n}\n", start) + 3]
    lock = tmp_path / "lock-frontend"
    lock.write_text("")

    def probe():
        script = f"{function}\napt_lock_free {lock}\n"
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True).returncode

    holder = subprocess.Popen(
        [sys.executable, "-c", "import fcntl, sys, time\nf = open(sys.argv[1], 'a')\n"
         "fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB)\nprint('held', flush=True)\ntime.sleep(60)", str(lock)],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        assert probe() == 1
    finally:
        holder.kill(); holder.wait()
    assert probe() == 0
