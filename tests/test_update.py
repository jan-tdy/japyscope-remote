import subprocess
import io
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import install.update as update_module
from install.update import (
    UpdateError,
    Updater,
    _apt_upgrade,
    _mount_is_busy,
    _read_update_settings,
    _releases_url,
    _safe_extract,
    _safe_extract_venv,
    _select_asset,
    _select_precompiled_venv_asset,
    _wait_for_mount_idle,
)


def add_file(bundle, name, data=b"x"):
    info = tarfile.TarInfo(name); info.size = len(data); bundle.addfile(info, io.BytesIO(data))


def test_safe_extract_accepts_application_tree(tmp_path):
    archive = tmp_path / "release.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        add_file(bundle, "release/firmware/main.py")
        add_file(bundle, "release/webui/app.py")
        add_file(bundle, "release/requirements.txt")
        add_file(bundle, "release/requirements.lock")
        add_file(bundle, "release/requirements-pyindi.lock")
    root = _safe_extract(archive, tmp_path / "out")
    assert root.name == "release"


def test_safe_extract_keeps_the_bundled_android_app(tmp_path):
    archive = tmp_path / "release.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        for name in ("firmware/main.py", "webui/app.py", "requirements.lock", "requirements-pyindi.lock"):
            add_file(bundle, f"release/{name}")
        add_file(bundle, "release/android-app/japyscope.apk", b"PK")
        add_file(bundle, "release/android-app/version.json", b"{}")
    root = _safe_extract(archive, tmp_path / "out")
    assert (root / "android-app" / "japyscope.apk").read_bytes() == b"PK"


def test_safe_extract_rejects_traversal(tmp_path):
    archive = tmp_path / "bad.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle: add_file(bundle, "../escape")
    with pytest.raises(UpdateError): _safe_extract(archive, tmp_path / "out")


def test_safe_extract_venv_accepts_symlinked_interpreter(tmp_path):
    archive = tmp_path / "venv.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        add_file(bundle, "japyscope-venv-trixie-armhf-v1/pyvenv.cfg", b"home = /usr/bin\n")
        add_file(bundle, "japyscope-venv-trixie-armhf-v1/bin/python3.13", b"#!elf\n")
        link = tarfile.TarInfo("japyscope-venv-trixie-armhf-v1/bin/python")
        link.type = tarfile.SYMTYPE
        # Absolute, as `python3 -m venv` creates by default; a target that
        # exists here, since the host may have no /usr/bin/python3.13.
        interpreter = tmp_path / "python3.13"
        interpreter.write_bytes(b"#!elf\n")
        link.linkname = str(interpreter)
        bundle.addfile(link)
    root = _safe_extract_venv(archive, tmp_path / "out")
    assert (root / "bin" / "python").is_symlink()


def test_safe_extract_venv_rejects_traversal(tmp_path):
    archive = tmp_path / "bad-venv.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle: add_file(bundle, "../escape")
    with pytest.raises(UpdateError): _safe_extract_venv(archive, tmp_path / "out")


def test_safe_extract_venv_rejects_non_venv_tree(tmp_path):
    archive = tmp_path / "not-a-venv.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle: add_file(bundle, "release/some_file.txt")
    with pytest.raises(UpdateError): _safe_extract_venv(archive, tmp_path / "out")


def test_select_asset_ignores_precompiled_venv_asset():
    release = {
        "assets": [
            {"name": "release.tar.gz", "digest": "sha256:" + "a" * 64},
            {"name": "japyscope-venv-trixie-armhf-v1.tar.gz", "digest": "sha256:" + "b" * 64},
        ]
    }
    asset, digest = _select_asset(release)
    assert asset["name"] == "release.tar.gz"
    assert digest == "a" * 64


def test_select_asset_falls_back_to_sidecar_when_digest_is_null(monkeypatch):
    # GitHub reports "digest": null for assets uploaded before digests existed.
    monkeypatch.setattr(
        update_module, "_download",
        lambda url, path, *a, **k: Path(path).write_text(("c" * 64) + "  release.tar.gz\n"),
    )
    release = {"assets": [
        {"name": "release.tar.gz", "digest": None},
        {"name": "release.tar.gz.sha256", "digest": None, "browser_download_url": "https://example.invalid/x"},
    ]}
    asset, digest = _select_asset(release)
    assert asset["name"] == "release.tar.gz"
    assert digest == "c" * 64


def test_select_precompiled_venv_asset_matches_codename_and_arch():
    release = {
        "assets": [
            {"name": "release.tar.gz", "digest": "sha256:" + "a" * 64},
            {"name": "japyscope-venv-trixie-armhf-v1.tar.gz", "digest": "sha256:" + "c" * 64},
        ]
    }
    selection = _select_precompiled_venv_asset(release, "v1", "trixie", "armhf")
    assert selection is not None
    asset, digest = selection
    assert asset["name"] == "japyscope-venv-trixie-armhf-v1.tar.gz"
    assert digest == "c" * 64


def test_select_precompiled_venv_asset_returns_none_when_missing():
    release = {"assets": [{"name": "release.tar.gz", "digest": "sha256:" + "a" * 64}]}
    assert _select_precompiled_venv_asset(release, "v1", "trixie", "armhf") is None


def test_select_precompiled_venv_asset_returns_none_for_other_os(tmp_path):
    release = {
        "assets": [
            {"name": "release.tar.gz", "digest": "sha256:" + "a" * 64},
            {"name": "japyscope-venv-bookworm-armhf-v1.tar.gz", "digest": "sha256:" + "c" * 64},
        ]
    }
    assert _select_precompiled_venv_asset(release, "v1", "trixie", "armhf") is None


def test_try_install_precompiled_venv_uses_matching_asset(tmp_path, monkeypatch):
    release = {"assets": [{"name": "japyscope-venv-trixie-armhf-v1.tar.gz", "browser_download_url": "unused", "digest": "sha256:deadbeef"}]}
    target = tmp_path / "releases" / "v1"; target.mkdir(parents=True)
    monkeypatch.setattr(update_module, "_os_codename", lambda: "trixie")
    monkeypatch.setattr(update_module, "_dpkg_architecture", lambda: "armhf")
    monkeypatch.setattr(update_module, "_download", lambda _url, path, max_size=None: path.write_bytes(b"venv-archive"))
    monkeypatch.setattr(update_module, "_sha256", lambda _path: "deadbeef")
    extracted_venv = tmp_path / "extracted-venv"; (extracted_venv / "bin").mkdir(parents=True)
    (extracted_venv / "bin" / "python").write_bytes(b"#!/usr/bin/env python3\n")
    (extracted_venv / "pyvenv.cfg").touch()
    monkeypatch.setattr(update_module, "_safe_extract_venv", lambda *_args: extracted_venv)
    monkeypatch.setattr(update_module.shutil, "move", lambda source, dest: Path(dest).symlink_to(source, target_is_directory=True))
    monkeypatch.setattr(update_module.subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(returncode=0))

    assert Updater._try_install_precompiled_venv(release, "v1", target) is True
    assert (target / ".venv").exists()


def test_try_install_precompiled_venv_falls_back_on_checksum_mismatch(tmp_path, monkeypatch):
    release = {"assets": [{"name": "japyscope-venv-trixie-armhf-v1.tar.gz", "browser_download_url": "unused", "digest": "sha256:deadbeef"}]}
    target = tmp_path / "releases" / "v1"; target.mkdir(parents=True)
    monkeypatch.setattr(update_module, "_os_codename", lambda: "trixie")
    monkeypatch.setattr(update_module, "_dpkg_architecture", lambda: "armhf")
    monkeypatch.setattr(update_module, "_download", lambda _url, path, max_size=None: path.write_bytes(b"venv-archive"))
    monkeypatch.setattr(update_module, "_sha256", lambda _path: "wrong-hash")

    assert Updater._try_install_precompiled_venv(release, "v1", target) is False
    assert not (target / ".venv").exists()


def test_try_install_precompiled_venv_falls_back_when_no_matching_asset(tmp_path, monkeypatch):
    release = {"assets": [{"name": "release.tar.gz", "digest": "sha256:" + "a" * 64}]}
    target = tmp_path / "releases" / "v1"; target.mkdir(parents=True)
    monkeypatch.setattr(update_module, "_os_codename", lambda: "trixie")
    monkeypatch.setattr(update_module, "_dpkg_architecture", lambda: "armhf")

    assert Updater._try_install_precompiled_venv(release, "v1", target) is False


@pytest.fixture(autouse=True)
def isolated_apt_lock(monkeypatch, tmp_path):
    """Keep tests off the host's real dpkg lock, which only root can open."""
    monkeypatch.setattr(update_module, "_APT_LOCK", tmp_path / "lock-frontend")


def test_apt_upgrade_never_touches_dist_upgrade(monkeypatch):
    calls = []
    def run(command, check=False, timeout=None, env=None):
        calls.append(command)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(update_module.subprocess, "run", run)
    _apt_upgrade()
    assert calls[0] == ["dpkg", "--configure", "-a"]  # self-heal before touching apt
    assert calls[1] == ["apt-get", "update"]
    assert calls[2][:3] == ["apt-get", "-y", "-o"]
    assert "upgrade" in calls[2]
    assert "dist-upgrade" not in calls[2] and "full-upgrade" not in calls[2]


def test_apt_upgrade_failure_raises_sys_001(monkeypatch):
    import subprocess as subprocess_module
    def run(command, check=False, timeout=None, env=None):
        if check:  # mirror real subprocess.run: check=False (dpkg heal) never raises
            raise subprocess_module.CalledProcessError(1, command)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(update_module.subprocess, "run", run)
    monkeypatch.setattr(update_module.time, "sleep", lambda _seconds: None)
    with pytest.raises(UpdateError, match="SYS-001"):
        _apt_upgrade()


def test_apt_upgrade_retries_transient_failure_then_succeeds(monkeypatch):
    import subprocess as subprocess_module
    calls = []
    attempts = {"apt_update": 0}
    def run(command, check=False, timeout=None, env=None):
        calls.append(list(command))
        if command == ["apt-get", "update"]:
            attempts["apt_update"] += 1
            if attempts["apt_update"] == 1:
                raise subprocess_module.CalledProcessError(1, command)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(update_module.subprocess, "run", run)
    monkeypatch.setattr(update_module.time, "sleep", lambda _seconds: None)
    _apt_upgrade()  # must not raise — second attempt succeeds
    assert calls.count(["dpkg", "--configure", "-a"]) == 2  # healed before each attempt
    assert calls.count(["apt-get", "update"]) == 2


def test_apt_upgrade_fails_fast_without_retry_on_readonly_root(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(update_module.subprocess, "run", lambda *a, **k: calls.append(a) or SimpleNamespace(returncode=0))
    monkeypatch.setattr(update_module, "_WRITABLE_PROBE", tmp_path / "missing-dir" / "probe")
    with pytest.raises(UpdateError, match="SYS-001.*read-only"):
        _apt_upgrade()
    assert calls == []  # never even tried apt/dpkg


def test_mount_is_busy_reflects_shared_db_flag(tmp_path, monkeypatch):
    import shared.db as db_module
    db_path = str(tmp_path / "japyscope.db")
    with db_module.db_session(db_path) as conn:
        db_module.StateRepo(conn).set("mount_busy", "true")
    original_db_session = db_module.db_session
    monkeypatch.setattr(db_module, "db_session", lambda *a, **k: original_db_session(db_path))
    assert _mount_is_busy() is True


def test_mount_is_busy_fails_open_when_db_unreachable(monkeypatch):
    import shared.db as db_module
    monkeypatch.setattr(db_module, "db_session", lambda *a, **k: (_ for _ in ()).throw(OSError("no db")))
    assert _mount_is_busy() is False


def test_wait_for_mount_idle_returns_once_mount_goes_idle(monkeypatch):
    busy = iter([True, True, False])
    monkeypatch.setattr(update_module, "_mount_is_busy", lambda: next(busy))
    monkeypatch.setattr(update_module.time, "sleep", lambda _seconds: None)
    _wait_for_mount_idle(timeout=100)  # must not raise or hang


def test_apt_upgrade_waits_for_mount_idle_before_each_attempt(monkeypatch):
    calls = []
    monkeypatch.setattr(update_module, "_mount_is_busy", lambda: False)
    monkeypatch.setattr(update_module, "_wait_for_mount_idle", lambda *a, **k: calls.append("waited"))
    monkeypatch.setattr(update_module.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0))
    _apt_upgrade()
    assert calls == ["waited"]


class _Ok:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeSystemd:
    """Fake clock plus systemctl; `crash_every` maps service -> restart period in seconds."""

    def __init__(self, monkeypatch, active=("japyscope-app.service", "japyscope-webui.service"), crash_every=None):
        self.now = 0.0
        self.active = set(active)
        self.crash_every = crash_every or {}
        monkeypatch.setattr(update_module.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(update_module.time, "sleep", self._sleep)
        monkeypatch.setattr(update_module.subprocess, "run", self._run)
        monkeypatch.setattr(update_module, "urlopen", lambda *a, **k: _Ok())

    def _sleep(self, seconds):
        self.now += seconds

    def _run(self, command, check=False, capture_output=False, text=False):
        service = command[-1]
        if command[:2] == ["systemctl", "is-active"]:
            return SimpleNamespace(returncode=0 if service in self.active else 3)
        restarts = int(self.now // self.crash_every[service]) if service in self.crash_every else 0
        return SimpleNamespace(
            returncode=0, stdout=f"NRestarts={restarts}\nActiveEnterTimestamp=t{restarts}\n"
        )


def test_health_check_fails_when_a_service_is_not_active(monkeypatch):
    _FakeSystemd(monkeypatch, active=("japyscope-app.service",))
    with pytest.raises(UpdateError):
        Updater._health_check()


def test_health_check_passes_after_stable_window(monkeypatch):
    fake = _FakeSystemd(monkeypatch)
    Updater._health_check()
    assert fake.now >= update_module._HEALTH_STABLE_WINDOW_S


def test_health_check_fails_when_service_crash_loops(monkeypatch):
    _FakeSystemd(monkeypatch, crash_every={"japyscope-app.service": 8})
    with pytest.raises(UpdateError):
        Updater._health_check()


def test_releases_url_stable_uses_latest_endpoint():
    assert _releases_url("jan-tdy/japyscope-remote", "stable") == "https://api.github.com/repos/jan-tdy/japyscope-remote/releases/latest"


def test_releases_url_prerelease_uses_list_endpoint():
    assert _releases_url("jan-tdy/japyscope-remote", "prerelease") == "https://api.github.com/repos/jan-tdy/japyscope-remote/releases"


def test_updater_defaults_to_stable_repo_latest_url():
    updater = Updater(Path("/opt/japyscope"))
    assert updater.repo == "jan-tdy/japyscope-remote"
    assert updater.channel == "stable"
    assert updater.api_url.endswith("/releases/latest")


def test_updater_latest_stable_returns_single_release(monkeypatch):
    updater = Updater(Path("/opt/japyscope"), channel="stable")
    monkeypatch.setattr(update_module, "_fetch_json", lambda url: {"tag_name": "v1"})
    assert updater.latest() == {"tag_name": "v1"}


def test_updater_latest_prerelease_skips_drafts(monkeypatch):
    updater = Updater(Path("/opt/japyscope"), channel="prerelease")
    releases = [
        {"tag_name": "v2-draft", "draft": True},
        {"tag_name": "v2-rc1", "draft": False, "prerelease": True},
        {"tag_name": "v1", "draft": False, "prerelease": False},
    ]
    monkeypatch.setattr(update_module, "_fetch_json", lambda url: releases)
    assert updater.latest() == {"tag_name": "v2-rc1", "draft": False, "prerelease": True}


def test_updater_latest_prerelease_raises_when_only_drafts(monkeypatch):
    updater = Updater(Path("/opt/japyscope"), channel="prerelease")
    monkeypatch.setattr(update_module, "_fetch_json", lambda url: [{"tag_name": "v2-draft", "draft": True}])
    with pytest.raises(UpdateError, match="no non-draft releases"):
        updater.latest()


def test_read_update_settings_reflects_devtools_selection(tmp_path, monkeypatch):
    import shared.db as db_module
    db_path = str(tmp_path / "japyscope.db")
    with db_module.db_session(db_path) as conn:
        db_module.SettingsRepo(conn).set("update_channel", "prerelease")
    original_db_session = db_module.db_session
    monkeypatch.setattr(db_module, "db_session", lambda *a, **k: original_db_session(db_path))
    repo, channel = _read_update_settings()
    assert repo == "jan-tdy/japyscope-remote"
    assert channel == "prerelease"


def test_read_update_settings_falls_back_when_db_unreachable(monkeypatch, tmp_path):
    import shared.db as db_module
    monkeypatch.setattr(db_module, "db_session", lambda *a, **k: (_ for _ in ()).throw(OSError("no db")))
    repo, channel = _read_update_settings()
    assert (repo, channel) == ("jan-tdy/japyscope-remote", "stable")


def test_health_error_rolls_back_current_symlink(tmp_path, monkeypatch):
    root = tmp_path / "root"; releases = root / "releases"; previous = releases / "old"
    previous.mkdir(parents=True); (root / "current").symlink_to(previous)
    updater = Updater(root)
    monkeypatch.setattr(updater, "latest", lambda: {"tag_name": "new"})
    monkeypatch.setattr(update_module, "_select_asset", lambda _release: ({"name": "release.tar.gz", "browser_download_url": "unused"}, "hash"))
    monkeypatch.setattr(update_module, "_download", lambda _url, path: path.write_bytes(b"archive"))
    monkeypatch.setattr(update_module, "_sha256", lambda _path: "hash")
    extracted = tmp_path / "extracted"; extracted.mkdir()
    monkeypatch.setattr(update_module, "_safe_extract", lambda *_args: extracted)
    monkeypatch.setattr(update_module.shutil, "move", lambda _source, target: target.mkdir())
    monkeypatch.setattr(update_module.subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(returncode=0))
    monkeypatch.setattr(updater, "_sync_system_files", lambda *_a, **_k: None)
    monkeypatch.setattr(updater, "_health_check", lambda: (_ for _ in ()).throw(UpdateError("unhealthy")))
    with pytest.raises(UpdateError): updater.apply()
    assert updater.current.resolve() == previous


def test_apply_syncs_system_files_from_the_new_release_before_restart(tmp_path, monkeypatch):
    root = tmp_path / "root"; releases = root / "releases"; previous = releases / "old"
    previous.mkdir(parents=True); (root / "current").symlink_to(previous)
    updater = Updater(root)
    monkeypatch.setattr(updater, "latest", lambda: {"tag_name": "new"})
    monkeypatch.setattr(update_module, "_select_asset", lambda _release: ({"name": "release.tar.gz", "browser_download_url": "unused"}, "hash"))
    monkeypatch.setattr(update_module, "_download", lambda _url, path: path.write_bytes(b"archive"))
    monkeypatch.setattr(update_module, "_sha256", lambda _path: "hash")
    extracted = tmp_path / "extracted"; (extracted / "install").mkdir(parents=True)
    (extracted / "install" / "sync-system-files.sh").touch()
    monkeypatch.setattr(update_module, "_safe_extract", lambda *_args: extracted)

    def fake_move(source, target):
        Path(target).mkdir()
        for entry in Path(source).iterdir():
            (Path(target) / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
    monkeypatch.setattr(update_module.shutil, "move", fake_move)

    calls = []
    monkeypatch.setattr(update_module.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or SimpleNamespace(returncode=0))
    monkeypatch.setattr(updater, "_health_check", lambda: None)

    tag = updater.apply()

    assert tag == "new"
    target = releases / "new"
    sync_calls = [c for c in calls if c[:1] == ["bash"]]
    assert sync_calls == [["bash", str(target / "install" / "sync-system-files.sh")]]
    # Must happen before the restart, or a changed systemd unit (e.g. a
    # NoNewPrivileges flip) would restart under the old unit definition.
    restart_index = calls.index(["systemctl", "restart", "japyscope-app.service", "japyscope-webui.service"])
    assert calls.index(sync_calls[0]) < restart_index


def test_apply_fails_and_rolls_back_when_new_release_has_no_sync_script(tmp_path, monkeypatch):
    root = tmp_path / "root"; releases = root / "releases"; previous = releases / "old"
    previous.mkdir(parents=True); (root / "current").symlink_to(previous)
    updater = Updater(root)
    monkeypatch.setattr(updater, "latest", lambda: {"tag_name": "new"})
    monkeypatch.setattr(update_module, "_select_asset", lambda _release: ({"name": "release.tar.gz", "browser_download_url": "unused"}, "hash"))
    monkeypatch.setattr(update_module, "_download", lambda _url, path: path.write_bytes(b"archive"))
    monkeypatch.setattr(update_module, "_sha256", lambda _path: "hash")
    extracted = tmp_path / "extracted"; extracted.mkdir()  # no install/sync-system-files.sh
    monkeypatch.setattr(update_module, "_safe_extract", lambda *_args: extracted)
    monkeypatch.setattr(update_module.shutil, "move", lambda _source, target: target.mkdir())
    monkeypatch.setattr(update_module.subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(returncode=0))
    with pytest.raises(UpdateError): updater.apply()
    assert updater.current.resolve() == previous


def test_venv_reusable_when_lock_files_are_identical(tmp_path):
    previous = tmp_path / "old"; target = tmp_path / "new"
    (previous / ".venv").mkdir(parents=True)
    target.mkdir()
    (previous / "requirements.lock").write_bytes(b"pinned==1.0\n")
    (target / "requirements.lock").write_bytes(b"pinned==1.0\n")
    (previous / "requirements-pyindi.lock").write_bytes(b"pyindi==2.0\n")
    (target / "requirements-pyindi.lock").write_bytes(b"pyindi==2.0\n")
    assert Updater._venv_reusable(previous, target) is True


def test_venv_not_reusable_when_a_lock_file_changed(tmp_path):
    previous = tmp_path / "old"; target = tmp_path / "new"
    (previous / ".venv").mkdir(parents=True)
    target.mkdir()
    (previous / "requirements.lock").write_bytes(b"pinned==1.0\n")
    (target / "requirements.lock").write_bytes(b"pinned==1.1\n")  # bumped
    (previous / "requirements-pyindi.lock").write_bytes(b"pyindi==2.0\n")
    (target / "requirements-pyindi.lock").write_bytes(b"pyindi==2.0\n")
    assert Updater._venv_reusable(previous, target) is False


def test_venv_not_reusable_without_a_previous_release():
    assert Updater._venv_reusable(None, Path("/irrelevant")) is False


def test_venv_not_reusable_when_previous_has_no_venv(tmp_path):
    previous = tmp_path / "old"; target = tmp_path / "new"
    previous.mkdir(); target.mkdir()  # no previous/.venv
    (previous / "requirements.lock").write_bytes(b"x")
    (target / "requirements.lock").write_bytes(b"x")
    (previous / "requirements-pyindi.lock").write_bytes(b"x")
    (target / "requirements-pyindi.lock").write_bytes(b"x")
    assert Updater._venv_reusable(previous, target) is False


def test_apply_reuses_previous_venv_when_requirements_unchanged(tmp_path, monkeypatch):
    root = tmp_path / "root"; releases = root / "releases"; previous = releases / "old"
    (previous / ".venv" / "bin").mkdir(parents=True)
    (previous / ".venv" / "bin" / "python").write_bytes(b"#!/usr/bin/env python3\n")
    (previous / "requirements.lock").write_bytes(b"pinned==1.0\n")
    (previous / "requirements-pyindi.lock").write_bytes(b"pyindi==2.0\n")
    (root / "current").symlink_to(previous)
    updater = Updater(root)
    monkeypatch.setattr(updater, "latest", lambda: {"tag_name": "new"})
    monkeypatch.setattr(update_module, "_select_asset", lambda _release: ({"name": "release.tar.gz", "browser_download_url": "unused"}, "hash"))
    monkeypatch.setattr(update_module, "_download", lambda _url, path: path.write_bytes(b"archive"))
    monkeypatch.setattr(update_module, "_sha256", lambda _path: "hash")

    extracted = tmp_path / "extracted"
    (extracted / "install").mkdir(parents=True)
    (extracted / "install" / "sync-system-files.sh").touch()
    # Same lock file contents as `previous` -- the reusable case.
    (extracted / "requirements.lock").write_bytes(b"pinned==1.0\n")
    (extracted / "requirements-pyindi.lock").write_bytes(b"pyindi==2.0\n")
    monkeypatch.setattr(update_module, "_safe_extract", lambda *_args: extracted)

    def fake_move(source, target):
        Path(target).mkdir()
        for entry in Path(source).iterdir():
            (Path(target) / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
    monkeypatch.setattr(update_module.shutil, "move", fake_move)

    calls = []
    monkeypatch.setattr(update_module.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or SimpleNamespace(returncode=0))
    monkeypatch.setattr(updater, "_health_check", lambda: None)

    tag = updater.apply()

    assert tag == "new"
    target_dir = releases / "new"
    assert (target_dir / ".venv" / "bin" / "python").is_file()
    # No venv-creation or pip-install calls -- the copied venv is reused.
    assert not any(c[:3] == ["python3", "-m", "venv"] for c in calls)
    assert not any("pip" in c for c in calls)
    # compileall still runs -- new release code (not just deps) can differ.
    assert any("compileall" in c for c in calls)


def test_sync_system_files_runs_the_release_script(tmp_path, monkeypatch):
    release = tmp_path / "release"; (release / "install").mkdir(parents=True)
    script = release / "install" / "sync-system-files.sh"; script.touch()
    calls = []
    monkeypatch.setattr(update_module.subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw)))
    Updater._sync_system_files(release)
    assert calls == [(["bash", str(script)], {"check": True, "timeout": 120})]


def test_sync_system_files_required_raises_when_script_missing(tmp_path):
    with pytest.raises(UpdateError):
        Updater._sync_system_files(tmp_path / "no-such-release")


def test_sync_system_files_optional_is_a_quiet_no_op_when_script_missing(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(update_module.subprocess, "run", lambda *a, **k: calls.append((a, k)))
    Updater._sync_system_files(tmp_path / "no-such-release", required=False)
    assert calls == []


def test_current_version_ignores_dangling_current_symlink(tmp_path):
    root = tmp_path / "root"; root.mkdir()
    (root / "current").symlink_to(root / "releases" / "gone")
    assert Updater(root).current_version() is None


def _stub_release(updater, monkeypatch, tmp_path, tag):
    monkeypatch.setattr(updater, "latest", lambda: {"tag_name": tag})
    monkeypatch.setattr(update_module, "_select_asset", lambda _release: ({"name": "release.tar.gz", "browser_download_url": "unused"}, "hash"))
    monkeypatch.setattr(update_module, "_download", lambda _url, path: path.write_bytes(b"archive"))
    monkeypatch.setattr(update_module, "_sha256", lambda _path: "hash")
    extracted = tmp_path / "extracted"; extracted.mkdir()
    monkeypatch.setattr(update_module, "_safe_extract", lambda *_args: extracted)
    monkeypatch.setattr(update_module.shutil, "move", lambda _source, target: Path(target).mkdir())
    monkeypatch.setattr(update_module.subprocess, "run", lambda *_a, **_k: SimpleNamespace(returncode=0))
    monkeypatch.setattr(updater, "_sync_system_files", lambda *_a, **_k: None)
    monkeypatch.setattr(updater, "_health_check", lambda: None)


def test_apply_reinstalls_when_current_points_at_a_deleted_release(tmp_path, monkeypatch):
    root = tmp_path / "root"; (root / "releases").mkdir(parents=True)
    (root / "current").symlink_to(root / "releases" / "new")  # dangling
    updater = Updater(root)
    _stub_release(updater, monkeypatch, tmp_path, "new")
    assert updater.apply() == "new"
    assert (root / "releases" / "new").is_dir()
    assert updater.current.resolve() == root / "releases" / "new"


def test_apply_replaces_leftover_release_directory(tmp_path, monkeypatch):
    root = tmp_path / "root"; releases = root / "releases"; previous = releases / "old"
    previous.mkdir(parents=True); (root / "current").symlink_to(previous)
    leftover = releases / "new"; leftover.mkdir(); (leftover / "stale").touch()
    updater = Updater(root)
    _stub_release(updater, monkeypatch, tmp_path, "new")
    assert updater.apply() == "new"
    assert not (releases / "new" / "stale").exists()
    assert updater.current.resolve() == releases / "new"


def test_fix_venv_shebangs_points_scripts_at_the_new_venv(tmp_path):
    venv = tmp_path / "releases" / "v1" / ".venv"; bin_dir = venv / "bin"; bin_dir.mkdir(parents=True)
    (bin_dir / "flask").write_bytes(b"#!/tmp/japyscope-venv/bin/python\nimport flask\n")
    (bin_dir / "pip").write_bytes(b"#!/opt/japyscope/releases/v0/.venv/bin/python3.13\nimport pip\n")
    (bin_dir / "system").write_bytes(b"#!/usr/bin/python3\nprint(1)\n")
    (bin_dir / "native").write_bytes(b"\x7fELF binary")
    (bin_dir / "python3").symlink_to("/usr/bin/python3")
    update_module._fix_venv_shebangs(venv)
    assert (bin_dir / "flask").read_bytes() == f"#!{bin_dir}/python\nimport flask\n".encode()
    assert (bin_dir / "pip").read_bytes() == f"#!{bin_dir}/python3.13\nimport pip\n".encode()
    assert (bin_dir / "system").read_bytes() == b"#!/usr/bin/python3\nprint(1)\n"
    assert (bin_dir / "native").read_bytes() == b"\x7fELF binary"
    assert (bin_dir / "python3").is_symlink()
    update_module._fix_venv_shebangs(venv)  # idempotent
    assert (bin_dir / "flask").read_bytes().startswith(f"#!{bin_dir}/python\n".encode())


def test_health_check_allows_full_window_when_ready_near_start_timeout(monkeypatch):
    fake = _FakeSystemd(monkeypatch)
    fake.active = set()
    original_sleep = fake._sleep

    def sleep(seconds):
        original_sleep(seconds)
        if fake.now >= update_module._HEALTH_START_TIMEOUT_S - 1:
            fake.active = {"japyscope-app.service", "japyscope-webui.service"}

    monkeypatch.setattr(update_module.time, "sleep", sleep)
    Updater._health_check()
    assert fake.now >= update_module._HEALTH_START_TIMEOUT_S + update_module._HEALTH_STABLE_WINDOW_S - 3


def test_health_check_fails_when_healthz_drops_during_the_window(monkeypatch):
    fake = _FakeSystemd(monkeypatch)
    monkeypatch.setattr(update_module, "urlopen", lambda *a, **k: _Ok() if fake.now % 8 else (_ for _ in ()).throw(OSError("down")))
    with pytest.raises(UpdateError):
        Updater._health_check()


def _scoped_run(monkeypatch, tmp_path, scope, apply_result="v2", apply_error=None, apt_error=None, before="v1"):
    written, steps = [], []
    monkeypatch.setattr(update_module, "_read_update_scope", lambda: scope)
    monkeypatch.setattr(update_module, "_write_update_status", lambda **fields: written.append(fields))

    def fake_apt(progress=None):
        steps.append("apt")
        progress("apt_checking"); progress("apt_upgrading")
        if apt_error: raise UpdateError(apt_error)
    monkeypatch.setattr(update_module, "_apt_upgrade", fake_apt)

    class FakeUpdater:
        def __init__(self, *a, **k): pass
        def current_version(self): return before
        def apply(self):
            steps.append("fw")
            if apply_error: raise UpdateError(apply_error)
            return apply_result
    monkeypatch.setattr(update_module, "Updater", FakeUpdater)
    rc = update_module.run_scoped(tmp_path, "o/r", "stable")
    return rc, steps, written


def test_run_scoped_runs_only_the_requested_steps_in_order(monkeypatch, tmp_path):
    rc, steps, written = _scoped_run(monkeypatch, tmp_path, ["apt", "fw"])
    assert rc == 0 and steps == ["apt", "fw"]
    assert [w["phase"] for w in written if "phase" in w][:3] == ["starting", "apt_checking", "apt_checking"]
    assert written[-1]["result"] == "success"

    rc, steps, written = _scoped_run(monkeypatch, tmp_path, ["apt"])
    assert steps == ["apt"] and written[-1]["result"] == "success"
    assert {"status": "idle", "phase": "apt_done"} in written

    rc, steps, _ = _scoped_run(monkeypatch, tmp_path, ["fw"])
    assert steps == ["fw"]


def test_run_scoped_apt_failure_is_recorded_but_does_not_block_the_release(monkeypatch, tmp_path):
    rc, steps, written = _scoped_run(monkeypatch, tmp_path, ["apt", "fw"], apt_error="SYS-001 broke")
    assert rc == 0 and steps == ["apt", "fw"]
    assert any(w.get("apt_error", "").startswith("SYS-001") for w in written)


def test_run_scoped_reports_up_to_date_and_failure(monkeypatch, tmp_path):
    rc, _, written = _scoped_run(monkeypatch, tmp_path, ["fw"], apply_result="v1", before="v1")
    assert rc == 0 and written[-1]["result"] == "up_to_date"
    rc, _, written = _scoped_run(monkeypatch, tmp_path, ["fw"], apply_error="OTA-001 down")
    assert rc == 1 and written[-1]["result"] == "failed"


def test_read_update_scope_defaults_to_everything(tmp_path, monkeypatch):
    import shared.db as db_module
    db_path = str(tmp_path / "japyscope.db")
    original = db_module.db_session
    monkeypatch.setattr(db_module, "db_session", lambda *a, **k: original(db_path))
    assert update_module._read_update_scope() == ["apt", "fw"]
    with original(db_path) as conn:
        db_module.SettingsRepo(conn).set("update_scope_request", "fw,bogus")
    assert update_module._read_update_scope() == ["fw"]


class _Body:
    def __init__(self, data):
        self._data = io.BytesIO(data)
    def read(self, *args):
        return self._data.read(*args)
    def __enter__(self):
        return self
    def __exit__(self, *exc):
        return False


def test_fetch_json_rejects_a_non_json_200_as_an_update_error(monkeypatch):
    # A captive portal or proxy answers 200 with an HTML page.
    monkeypatch.setattr(update_module, "urlopen", lambda *_a, **_k: _Body(b"<html>sign in</html>"))
    with pytest.raises(UpdateError):
        update_module._fetch_json("https://example.invalid/releases/latest")


@pytest.mark.parametrize("sidecar", [b"", b"\n  \n", b"\xff\xfe"])
def test_empty_or_garbage_checksum_sidecar_is_an_invalid_checksum_not_a_crash(monkeypatch, sidecar):
    release = {"assets": [
        {"name": "release.tar.gz", "browser_download_url": "unused"},
        {"name": "release.tar.gz.sha256", "browser_download_url": "unused"},
        {"name": "japyscope-venv-trixie-armhf-v1.tar.gz", "browser_download_url": "unused"},
        {"name": "japyscope-venv-trixie-armhf-v1.tar.gz.sha256", "browser_download_url": "unused"},
    ]}
    monkeypatch.setattr(update_module, "_download", lambda _url, path, max_size=None: path.write_bytes(sidecar))
    with pytest.raises(UpdateError):
        _select_asset(release)
    assert _select_precompiled_venv_asset(release, "v1", "trixie", "armhf") is None


@pytest.mark.parametrize("error", [ValueError("bad json"), KeyError("tag"), tarfile.ReadError("not a gzip file")])
def test_apply_records_failed_for_unexpected_exception_types(monkeypatch, tmp_path, error):
    written = []
    monkeypatch.setattr(update_module, "_write_update_status", lambda **fields: written.append(fields))

    def broken_latest(self):
        raise error
    monkeypatch.setattr(Updater, "latest", broken_latest)
    with pytest.raises(type(error)):
        Updater(tmp_path, repo="o/r", channel="stable").apply()
    assert written[0]["status"] == "running"
    assert written[-1]["status"] == "failed"


def test_run_scoped_reports_failure_for_unexpected_exception_types(monkeypatch, tmp_path):
    rc, _, written = _scoped_run(monkeypatch, tmp_path, ["fw"], apply_error=None)
    assert rc == 0  # sanity: the helper's success path

    monkeypatch.setattr(update_module, "Updater", type("Boom", (), {
        "__init__": lambda self, *a, **k: None,
        "current_version": lambda self: "v1",
        "apply": lambda self: (_ for _ in ()).throw(tarfile.ReadError("not a gzip file")),
    }))
    written.clear()
    rc = update_module.run_scoped(tmp_path, "o/r", "stable")
    assert rc == 1
    assert written[-1]["result"] == "failed"


@pytest.mark.parametrize("tag, current, expected", [
    ("v0.60.0", "v0.59.0", True),
    ("v0.10.0", "v0.9.1", True),   # numeric, not lexical, ordering
    ("v0.9.1", "v0.10.0", False),  # a backport published later is not an upgrade
    ("v1.0.0", "v1.0.0", False),
    ("v1.0.0", "v1.0.0-rc1", True),
    ("v1.0.0-rc1", "v1.0.0", False),
    ("v1.0.0", None, True),
    ("v1.2.10-rc10", "v1.2.10-rc9", True),   # numeric within the pre-release suffix
    ("v1.0.0-rc2", "v1.0.0-rc10", False),    # was a "downgrade" under string order
    ("v1.2.3", "v1.2.3-4-gabc1234", False),  # a git-describe build past the tag is newer than the tag
    ("v1.2.4", "v1.2.3-4-gabc1234", True),
    ("v1.2.3.4", "v1.2.3", True),
    ("nightly-2", "nightly-1", True),  # not versions: any different tag is an update
    ("v1.0.0", "nightly-1", True),
    ("V0.48.0", "V0.47.0", True),   # release.yml accepts an uppercase V prefix
    ("V0.47.0", "v0.48.0", False),
    ("v0.48.0", "V0.47.0", True),
])
def test_is_update_only_accepts_newer_versions(tag, current, expected):
    assert update_module._is_update(tag, current) is expected


def test_apply_and_check_do_not_downgrade_to_an_older_latest_release(tmp_path, monkeypatch):
    root = tmp_path / "root"; (root / "releases" / "v0.10.0").mkdir(parents=True)
    (root / "current").symlink_to(root / "releases" / "v0.10.0")
    updater = Updater(root)
    monkeypatch.setattr(Updater, "latest", lambda self: {"tag_name": "v0.9.1", "assets": []})
    written = []
    monkeypatch.setattr(update_module, "_write_update_status", lambda **fields: written.append(fields))
    assert updater.check() == ("v0.9.1", False)
    assert updater.apply() == "v0.10.0"
    assert updater.current.resolve() == root / "releases" / "v0.10.0"
    assert not (root / "releases" / "v0.9.1").exists()
    assert written[-1] == {"status": "idle", "phase": "up_to_date"}


def _stub_install(monkeypatch, tmp_path, downloads):
    monkeypatch.setattr(update_module, "_select_asset", lambda _release: ({"name": "release.tar.gz", "browser_download_url": "unused"}, "hash"))
    monkeypatch.setattr(update_module, "_download", lambda _url, path: (downloads.append(path.name), path.write_bytes(b"archive")))
    monkeypatch.setattr(update_module, "_sha256", lambda _path: "hash")
    extracted = tmp_path / "extracted"; extracted.mkdir(exist_ok=True)
    monkeypatch.setattr(update_module, "_safe_extract", lambda *_args: extracted)
    monkeypatch.setattr(update_module.shutil, "move", lambda _source, target: Path(target).mkdir())
    monkeypatch.setattr(update_module.subprocess, "run", lambda *_a, **_k: SimpleNamespace(returncode=0))
    monkeypatch.setattr(update_module, "_write_update_status", lambda **_fields: None)


def test_rolled_back_tag_is_not_retried_until_a_newer_tag_appears(tmp_path, monkeypatch):
    root = tmp_path / "root"; previous = root / "releases" / "v1"
    previous.mkdir(parents=True); (root / "current").symlink_to(previous)
    updater = Updater(root)
    latest = {"tag_name": "v2"}
    monkeypatch.setattr(updater, "latest", lambda: latest)
    downloads = []
    _stub_install(monkeypatch, tmp_path, downloads)
    health = {"ok": False}
    monkeypatch.setattr(updater, "_sync_system_files", lambda *_a, **_k: None)
    monkeypatch.setattr(updater, "_health_check", lambda: None if health["ok"] else (_ for _ in ()).throw(UpdateError("unhealthy")))

    with pytest.raises(UpdateError): updater.apply()
    assert len(downloads) == 1
    assert (root / "releases" / "v2").exists()

    assert updater.check() == ("v2", False)
    assert updater.apply() == "v1"
    assert len(downloads) == 1
    assert updater.current.resolve() == previous

    health["ok"] = True
    latest["tag_name"] = "v3"
    assert updater.check() == ("v3", True)
    assert updater.apply() == "v3"
    assert not (root / ".rolled-back-tag").exists()


def _apply_with_fake_release(tmp_path, monkeypatch, health_check):
    root = tmp_path / "root"; previous = root / "releases" / "old"
    previous.mkdir(parents=True); (root / "current").symlink_to(previous)
    updater = Updater(root)
    monkeypatch.setattr(updater, "latest", lambda: {"tag_name": "new"})
    monkeypatch.setattr(update_module, "_select_asset", lambda _release: ({"name": "release.tar.gz", "browser_download_url": "unused"}, "hash"))
    monkeypatch.setattr(update_module, "_download", lambda _url, path: path.write_bytes(b"archive"))
    monkeypatch.setattr(update_module, "_sha256", lambda _path: "hash")
    extracted = tmp_path / "extracted"; (extracted / "install").mkdir(parents=True)
    (extracted / "install" / "sync-system-files.sh").touch()
    monkeypatch.setattr(update_module, "_safe_extract", lambda *_args: extracted)

    def fake_move(source, target):
        Path(target).mkdir()
        for entry in Path(source).iterdir():
            (Path(target) / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
    monkeypatch.setattr(update_module.shutil, "move", fake_move)
    monkeypatch.setattr(update_module.subprocess, "run", lambda cmd, **kw: SimpleNamespace(returncode=0))
    monkeypatch.setattr(updater, "_health_check", health_check)
    return updater, root / "releases" / "new"


def test_apply_marks_the_healthy_release_as_completely_installed(tmp_path, monkeypatch):
    # install.sh removes a release directory without this marker, which for an
    # OTA-installed live release would delete the running application.
    updater, target = _apply_with_fake_release(tmp_path, monkeypatch, lambda: None)
    assert updater.apply() == "new"
    assert (target / ".install-complete").exists()


def test_rolled_back_release_is_not_marked_as_completely_installed(tmp_path, monkeypatch):
    def unhealthy():
        raise UpdateError("not healthy")
    updater, target = _apply_with_fake_release(tmp_path, monkeypatch, unhealthy)
    with pytest.raises(UpdateError):
        updater.apply()
    assert not (target / ".install-complete").exists()


def test_apply_waits_for_the_mount_to_be_idle_before_restarting_the_app(tmp_path, monkeypatch):
    # Restarting the controller mid-slew leaves a real mount moving unattended.
    calls = []
    updater, _target = _apply_with_fake_release(tmp_path, monkeypatch, lambda: None)
    monkeypatch.setattr(update_module.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or SimpleNamespace(returncode=0))
    monkeypatch.setattr(update_module, "_wait_for_mount_idle", lambda *a, **k: calls.append("wait-idle"))
    monkeypatch.setattr(update_module, "_write_update_status", lambda **fields: calls.append(f"status:{fields.get('status')}"))
    assert updater.apply() == "new"
    restart = ["systemctl", "restart", "japyscope-app.service", "japyscope-webui.service"]
    # After the system-file sync (long enough for a jog to start), and before
    # "success" is published, as the wait can last minutes.
    assert calls.index("wait-idle") < calls.index("status:success") < calls.index(restart)
    assert calls.index("wait-idle") > max(i for i, c in enumerate(calls) if isinstance(c, list) and c[:1] == ["bash"])


def test_apply_waits_for_an_idle_mount_before_the_rollback_restart_too(tmp_path, monkeypatch):
    def unhealthy():
        raise UpdateError("not healthy")
    calls = []
    updater, _target = _apply_with_fake_release(tmp_path, monkeypatch, unhealthy)
    monkeypatch.setattr(update_module.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or SimpleNamespace(returncode=0))
    monkeypatch.setattr(update_module, "_wait_for_mount_idle", lambda *a, **k: calls.append("wait-idle"))
    with pytest.raises(UpdateError):
        updater.apply()
    restart = ["systemctl", "restart", "japyscope-app.service", "japyscope-webui.service"]
    rollback_restart = len(calls) - 1 - calls[::-1].index(restart)
    assert calls[rollback_restart - 1] == "wait-idle"


_HOLD_APT_LOCK = (
    "import fcntl, sys, time\n"
    "f = open(sys.argv[1], 'a')\n"
    "fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
    "print('held', flush=True)\n"
    "time.sleep(60)\n"
)


def _hold_apt_lock_like_apt(path):
    import subprocess as subprocess_module
    import sys
    holder = subprocess_module.Popen([sys.executable, "-c", _HOLD_APT_LOCK, str(path)], stdout=subprocess_module.PIPE, text=True)
    assert holder.stdout.readline().strip() == "held"
    return holder


def test_apt_lock_probe_sees_a_lock_held_the_way_apt_takes_it(monkeypatch):
    # apt/dpkg lock with fcntl(F_SETLK); a flock() probe reports such a lock as free.
    lock = update_module._APT_LOCK
    lock.write_text("")
    holder = _hold_apt_lock_like_apt(lock)
    try:
        monkeypatch.setattr(update_module.time, "sleep", lambda _seconds: None)
        with pytest.raises(UpdateError, match="SYS-001"):
            update_module._wait_for_apt_lock(timeout=0.2)
    finally:
        holder.kill(); holder.wait()
    update_module._wait_for_apt_lock(timeout=0.2)  # released: returns at once


def test_apply_removes_superseded_releases_and_stale_temp_dirs_but_keeps_the_rollback_targets(tmp_path, monkeypatch):
    updater, _target = _apply_with_fake_release(tmp_path, monkeypatch, lambda: None)
    releases = updater.releases
    for name in ("v0.1.0", "v0.2.0", "failed-one", "tmpkilled"):
        (releases / name).mkdir()
    (updater.root / "tmpkilled").mkdir()
    (updater.root / ".rolled-back-tag").write_text("failed-one")
    assert updater.apply() == "new"
    assert sorted(p.name for p in releases.iterdir()) == ["failed-one", "new", "old"]
    assert not (updater.root / "tmpkilled").exists()


def test_apply_prunes_nothing_when_there_is_no_known_good_release(tmp_path, monkeypatch):
    updater, _target = _apply_with_fake_release(tmp_path, monkeypatch, lambda: None)
    (updater.releases / "v0.1.0").mkdir()
    updater.current.unlink()
    updater.apply()
    assert (updater.releases / "v0.1.0").is_dir()


def test_apply_refuses_to_download_when_the_disk_is_nearly_full(tmp_path, monkeypatch):
    updater, target = _apply_with_fake_release(tmp_path, monkeypatch, lambda: None)
    monkeypatch.setattr(update_module.shutil, "disk_usage", lambda _path: SimpleNamespace(free=64 * 1024 * 1024))
    monkeypatch.setattr(update_module, "_download", lambda *_a: pytest.fail("downloaded despite a full disk"))
    with pytest.raises(UpdateError, match="free disk space"):
        updater.apply()
    assert not target.exists()


def test_apply_syncs_system_files_only_after_the_release_is_live(tmp_path, monkeypatch):
    # The sync starts units a release adds; they must run the new code, not the old `current`.
    calls = []
    updater, target = _apply_with_fake_release(tmp_path, monkeypatch, lambda: None)
    real_flip = updater._flip
    monkeypatch.setattr(updater, "_flip", lambda t: (calls.append("flip"), real_flip(t))[1])
    monkeypatch.setattr(updater, "_sync_system_files", lambda *_a, **_k: calls.append(f"sync:{updater.current.resolve().name}"))
    updater.apply()
    assert calls == ["flip", "sync:new"]


def test_wait_idle_action_returns_once_the_mount_is_idle(monkeypatch, capsys):
    monkeypatch.setattr(update_module, "_mount_is_busy", lambda: False)
    assert update_module.main(["wait-idle"]) == 0
    assert "mount idle" in capsys.readouterr().out


def _fail_pip(monkeypatch, calls):
    def run(cmd, **kw):
        calls.append(cmd)
        if "pip" in cmd:
            raise subprocess.CalledProcessError(1, cmd)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(update_module.subprocess, "run", run)


def test_failure_before_the_flip_leaves_the_running_release_alone(tmp_path, monkeypatch):
    # #402: a pip timeout must not mark the tag rolled back (which would skip
    # the release until another tag appears) nor restart the controller.
    calls = []
    updater, target = _apply_with_fake_release(tmp_path, monkeypatch, lambda: None)
    _fail_pip(monkeypatch, calls)
    with pytest.raises(UpdateError, match="before going live"):
        updater.apply()
    assert not any(cmd[:2] == ["systemctl", "restart"] for cmd in calls)
    assert not updater._rolled_back_marker.exists()
    assert not target.exists()
    assert updater.current.resolve().name == "old"
    assert updater._is_new_release("new", "old")


def test_rollback_still_restarts_and_records_failure_when_resync_times_out(tmp_path, monkeypatch):
    # #401: TimeoutExpired from the rollback's sync-system-files.sh must not
    # escape the handler before the status and the restart.
    calls, statuses = [], []
    def unhealthy():
        raise UpdateError("not healthy")
    updater, _target = _apply_with_fake_release(tmp_path, monkeypatch, unhealthy)

    def run(cmd, **kw):
        calls.append(cmd)
        if cmd[:1] == ["bash"] and "old" in cmd[1]:
            raise subprocess.TimeoutExpired(cmd, 120)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(update_module.subprocess, "run", run)
    (updater.current.resolve() / "install").mkdir()
    (updater.current.resolve() / "install" / "sync-system-files.sh").touch()
    monkeypatch.setattr(update_module, "_write_update_status", lambda **fields: statuses.append(fields))
    with pytest.raises(UpdateError, match="rolled back"):
        updater.apply()
    restart = ["systemctl", "restart", "japyscope-app.service", "japyscope-webui.service"]
    assert calls.count(restart) == 2  # the new release's, then the rollback's
    assert statuses[-1]["status"] == "failed" and statuses[-1]["phase"] == "rolled_back"
    assert updater.current.resolve().name == "old"
