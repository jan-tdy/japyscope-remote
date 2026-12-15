import os
import tempfile
import time

import pytest

import shared.db as db_module
from shared.db import (
    AccessCodeRepo,
    CatalogRepo,
    MAX_TELESCOPE_EVENT_OUTBOX_ROWS,
    SettingsRepo,
    StateRepo,
    TelescopeEventOutboxRepo,
    TelescopePairingRepo,
    connect,
    hash_password,
    init_db,
    verify_password,
)


@pytest.fixture
def conn():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    c = connect(path)
    init_db(c)
    yield c
    c.close()
    os.unlink(path)


def test_default_settings_seeded(conn):
    settings = SettingsRepo(conn)
    state = StateRepo(conn)
    assert settings.get("timezone") == "UTC"
    # A fresh install no longer seeds the well-known "1234" default
    # (jan-tdy/japyscope-remote#35) — it gets a random per-device code
    # instead, left in `state` (not `settings`) so ControllerUI can show
    # it to the owner until they pick their own.
    assert settings.get("sudo_password_is_default") == "1"
    default_password = state.get("sudo_password_first_boot")
    assert default_password is not None
    assert len(default_password) == 4 and default_password.isdigit()
    assert settings.get("sudo_password") != default_password
    assert settings.verify_password("sudo_password", default_password) is True


def test_fresh_install_does_not_use_well_known_default_password(conn):
    # Regression test for jan-tdy/japyscope-remote#35: the seeded password
    # must not be the old hardcoded "1234" that every device used to share.
    settings = SettingsRepo(conn)
    state = StateRepo(conn)
    assert state.get("sudo_password_first_boot") != "1234"
    assert settings.verify_password("sudo_password", "1234") is False


def test_fresh_install_password_is_randomized_per_device():
    fd1, path1 = tempfile.mkstemp(suffix=".db")
    os.close(fd1)
    fd2, path2 = tempfile.mkstemp(suffix=".db")
    os.close(fd2)
    conn1 = connect(path1)
    conn2 = connect(path2)
    try:
        init_db(conn1)
        init_db(conn2)
        password1 = StateRepo(conn1).get("sudo_password_first_boot")
        password2 = StateRepo(conn2).get("sudo_password_first_boot")
        assert password1 != password2
    finally:
        conn1.close()
        conn2.close()
        os.unlink(path1)
        os.unlink(path2)


def test_passwords_are_salted_and_verified(conn):
    settings = SettingsRepo(conn)
    settings.set_password("sudo_password", "9876")
    first = settings.get("sudo_password")
    settings.set_password("sudo_password", "9876")
    assert settings.get("sudo_password") != first
    assert settings.verify_password("sudo_password", "9876") is True
    assert settings.verify_password("sudo_password", "1234") is False


def test_verify_password_accepts_a_hash_from_a_lower_iteration_count(monkeypatch):
    # Raising PASSWORD_ITERATIONS later (to follow updated guidance) must
    # not lock out every password hashed under whatever lower value it
    # used to hold -- hash_password() embeds the count it actually used,
    # and verify_password() must honor that, not the current constant.
    monkeypatch.setattr(db_module, "PASSWORD_ITERATIONS", 1_000)
    old_hash = hash_password("hunter2")
    assert f"$1000$" in old_hash

    monkeypatch.setattr(db_module, "PASSWORD_ITERATIONS", 600_000)
    assert verify_password("hunter2", old_hash) is True
    assert verify_password("wrong", old_hash) is False


def test_verify_password_rejects_a_suspiciously_low_iteration_count():
    forged = f"pbkdf2_sha256$1${'A' * 22}${'B' * 43}"
    assert verify_password("anything", forged) is False


def test_settings_roundtrip(conn):
    settings = SettingsRepo(conn)
    settings.set("timezone", "Europe/Madrid")
    assert settings.get("timezone") == "Europe/Madrid"


def test_multiple_catalogs_are_independent(conn):
    repo = CatalogRepo(conn)
    a = repo.create_catalog("Variable stars")
    b = repo.create_catalog("Alignment references")
    repo.add_item(a, "V445 Her", ra="18h24m11s", dec="+12°09′", type_="star")
    repo.add_item(b, "Chimney reference point", type_="reference")

    assert [row["name"] for row in repo.list_items(a)] == ["V445 Her"]
    assert [row["name"] for row in repo.list_items(b)] == ["Chimney reference point"]
    assert {row["name"] for row in repo.list_catalogs()} == {"Variable stars", "Alignment references"}


def test_deleting_catalog_cascades_items(conn):
    repo = CatalogRepo(conn)
    cat_id = repo.create_catalog("Temp")
    repo.add_item(cat_id, "Object 1")
    repo.delete_catalog(cat_id)
    assert repo.list_items(cat_id) == []


def test_merge_items_updates_by_name_instead_of_duplicating(conn):
    # catalog_items.name has no UNIQUE constraint -- add_items() always
    # inserts, so re-importing the same CSV doubled every object.
    # merge_items() is the by-name alternative.
    repo = CatalogRepo(conn)
    cat_id = repo.create_catalog("Messier")
    repo.add_item(cat_id, "M31", "00:00:00", "+00:00:00", note="stale")

    inserted, updated = repo.merge_items(cat_id, [
        ("M31", "00:42:44", "+41:16:09", "Galaxy", "fresh"),
        ("M42", "05:35:17", "-05:23:28", "Nebula", "new"),
    ])
    assert (inserted, updated) == (1, 1)

    items = {row["name"]: row for row in repo.list_items(cat_id)}
    assert set(items) == {"M31", "M42"}
    assert items["M31"]["ra"] == "00:42:44" and items["M31"]["note"] == "fresh"
    assert items["M42"]["ra"] == "05:35:17"


def test_merge_items_only_updates_the_first_of_several_pre_existing_duplicates(conn):
    # A catalog that already has duplicate names from before merge_items()
    # existed must not have merge pick an arbitrary one, nor delete the
    # others -- only the first by id is touched.
    repo = CatalogRepo(conn)
    cat_id = repo.create_catalog("Messier")
    first_id = repo.add_item(cat_id, "M31", "00:00:00", "+00:00:00")
    second_id = repo.add_item(cat_id, "M31", "11:11:11", "+11:11:11")

    inserted, updated = repo.merge_items(cat_id, [("M31", "00:42:44", "+41:16:09", "Galaxy", "")])
    assert (inserted, updated) == (0, 1)

    assert repo.get_item(first_id)["ra"] == "00:42:44"
    assert repo.get_item(second_id)["ra"] == "11:11:11"  # left alone, not deleted
    assert len(repo.list_items(cat_id)) == 2


def test_state_is_separate_from_settings(conn):
    state = StateRepo(conn)
    state.set("parked", "true")
    state.set("aligned", "false")
    assert state.get("parked") == "true"
    assert SettingsRepo(conn).get("parked") is None


def test_state_get_updated_at_tracks_when_a_key_was_last_set(conn):
    state = StateRepo(conn)
    assert state.get_updated_at("parked") is None  # never set
    before = time.time()
    state.set("parked", "true")
    after = time.time()
    assert before <= state.get_updated_at("parked") <= after

    state.set("parked", "false")  # re-set updates the timestamp too
    assert state.get_updated_at("parked") >= after


def test_concurrent_connections_read_during_write(conn):
    # jan-tdy/japyscope-remote#36: the firmware (one long-lived connection,
    # ~1 Hz state writes) and the Web UI (one connection per request) share
    # one SQLite file. Without WAL, a writer's transaction blocks readers
    # until it commits; with WAL a reader on its own connection can proceed
    # while another connection's write transaction is still open.
    db_path = conn.execute("PRAGMA database_list").fetchone()["file"]
    writer = connect(db_path)
    reader = connect(db_path)
    try:
        state = StateRepo(writer)
        state.set("ra", "12:34:56.0")

        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            "UPDATE state SET value = ? WHERE key = ?", ("13:00:00.0", "ra")
        )
        # The write transaction is still open (no commit yet) - a read on a
        # separate connection must not block or raise "database is locked".
        row = reader.execute("SELECT value FROM state WHERE key = ?", ("ra",)).fetchone()
        assert row["value"] == "12:34:56.0"
        writer.commit()

        row = reader.execute("SELECT value FROM state WHERE key = ?", ("ra",)).fetchone()
        assert row["value"] == "13:00:00.0"
    finally:
        writer.close()
        reader.close()


def test_access_code_expiry(conn):
    codes = AccessCodeRepo(conn)
    codes.issue("123456", ttl_seconds=60)
    assert codes.is_valid("123456") is True
    assert codes.is_valid("000000") is False

    codes.issue("999999", ttl_seconds=-1)  # already expired
    assert codes.is_valid("999999") is False


def test_access_code_revoke(conn):
    codes = AccessCodeRepo(conn)
    codes.issue("123456", ttl_seconds=60)
    codes.revoke("123456")
    assert codes.is_valid("123456") is False
    assert codes.consume("123456") is False


def test_telescope_event_outbox_enqueue_and_drain(conn):
    outbox = TelescopeEventOutboxRepo(conn)
    outbox.enqueue("event-1", "V445Her", started_at=1000.0, ended_at=1100.0, ra="18h", dec="+45d")
    outbox.enqueue("event-2", "AG Dra", started_at=1200.0, ended_at=1260.0)
    assert outbox.count() == 2

    batch = outbox.list_batch(limit=10)
    assert [row["event_id"] for row in batch] == ["event-1", "event-2"]
    assert batch[0]["object_name"] == "V445Her"
    assert batch[0]["ra"] == "18h" and batch[0]["dec"] == "+45d"
    assert batch[1]["ra"] == "" and batch[1]["dec"] == ""

    outbox.delete_many(["event-1"])
    assert outbox.count() == 1
    assert outbox.list_batch()[0]["event_id"] == "event-2"


def test_telescope_event_outbox_enqueue_is_idempotent_on_event_id(conn):
    outbox = TelescopeEventOutboxRepo(conn)
    outbox.enqueue("event-1", "V445Her", started_at=1000.0, ended_at=1100.0)
    outbox.enqueue("event-1", "V445Her", started_at=1000.0, ended_at=1100.0)
    assert outbox.count() == 1


def test_telescope_event_outbox_evicts_oldest_past_cap(conn):
    outbox = TelescopeEventOutboxRepo(conn)
    for i in range(MAX_TELESCOPE_EVENT_OUTBOX_ROWS + 5):
        outbox.enqueue(f"event-{i}", "V445Her", started_at=float(i), ended_at=float(i) + 100)
    assert outbox.count() == MAX_TELESCOPE_EVENT_OUTBOX_ROWS
    # The oldest five (by created_at, effectively insertion order here) were
    # dropped, not the newest.
    remaining_ids = {row["event_id"] for row in outbox.list_batch(limit=MAX_TELESCOPE_EVENT_OUTBOX_ROWS)}
    assert "event-0" not in remaining_ids
    assert f"event-{MAX_TELESCOPE_EVENT_OUTBOX_ROWS + 4}" in remaining_ids


def test_telescope_pairing_lifecycle(conn):
    pairing = TelescopePairingRepo(conn)
    assert pairing.current() is None

    pairing.start("pairing-1", "123456", ttl_seconds=60)
    row = pairing.current()
    assert row is not None
    assert row["pairing_id"] == "pairing-1" and row["code"] == "123456"

    # Starting a new attempt replaces the previous one -- only one code can
    # be on screen at a time.
    pairing.start("pairing-2", "654321", ttl_seconds=60)
    row = pairing.current()
    assert row["pairing_id"] == "pairing-2" and row["code"] == "654321"

    pairing.clear()
    assert pairing.current() is None


def test_telescope_pairing_expires(conn):
    pairing = TelescopePairingRepo(conn)
    pairing.start("pairing-1", "123456", ttl_seconds=-1)  # already expired
    assert pairing.current() is None


def test_connect_retries_when_switching_a_new_database_to_wal_is_locked(tmp_path, monkeypatch):
    import sqlite3
    real_connect = sqlite3.connect

    class LockedTwice:
        def __init__(self, conn):
            self._conn = conn
            self.failures = 2

        def execute(self, sql, *args):
            if sql.startswith("PRAGMA journal_mode") and self.failures:
                self.failures -= 1
                raise sqlite3.OperationalError("database is locked")
            return self._conn.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: LockedTwice(real_connect(*args, **kwargs)))
    conn = db_module.connect(str(tmp_path / "fresh.db"))
    assert conn.failures == 0
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_connect_does_not_retry_other_database_errors(tmp_path, monkeypatch):
    import sqlite3
    real_connect = sqlite3.connect

    class Broken:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args):
            if sql.startswith("PRAGMA journal_mode"):
                raise sqlite3.OperationalError("disk I/O error")
            return self._conn.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: Broken(real_connect(*args, **kwargs)))
    with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
        db_module.connect(str(tmp_path / "fresh.db"))


def test_merge_items_looks_the_existing_names_up_once_not_once_per_row(conn):
    # name has no index: a SELECT per row made a big import O(n^2) while holding the write lock.
    repo = CatalogRepo(conn)
    cat_id = repo.create_catalog("Big")
    repo.add_item(cat_id, "obj-0", "00:00:00", "+00:00:00")
    statements = []
    conn.set_trace_callback(statements.append)
    inserted, updated = repo.merge_items(cat_id, [(f"obj-{i}", "01:00:00", "+01:00:00", "", "") for i in range(300)])
    conn.set_trace_callback(None)
    assert (inserted, updated) == (299, 1)
    assert sum(1 for s in statements if s.lstrip().upper().startswith("SELECT")) == 1


def test_merge_items_collapses_a_name_repeated_inside_the_import(conn):
    repo = CatalogRepo(conn)
    cat_id = repo.create_catalog("Messier")
    inserted, updated = repo.merge_items(cat_id, [
        ("M31", "00:42:44", "+41:16:09", "Galaxy", "first"),
        ("M31", "00:42:45", "+41:16:10", "Galaxy", "second"),
    ])
    assert (inserted, updated) == (1, 1)
    (only,) = repo.list_items(cat_id)
    assert only["note"] == "second"
